import json
import os
import shutil
import time
import unittest
from unittest import mock

from cas import profiles as prof
from cas.config import Config, Profile, cas_home
from tests.helpers import IsolatedHome


class ProfilesTest(IsolatedHome):
    def make(self, name="work"):
        p = Profile(name=name, config_dir=self.home / ".claude-accounts" / "profiles" / name)
        prof.create_dir(p)
        return p

    def backups(self):
        d = self.home / ".claude-accounts" / "backups"
        return [p for p in sorted(d.rglob("*")) if p.is_file()]

    def test_create_links_and_seed(self):
        (self.hub / "settings.json").write_text(json.dumps({"model": "opus"}))
        (self.hub / "CLAUDE.md").write_text("# shared memory\n")
        (self.hub / "rules").mkdir()
        (self.hub / "plugins").mkdir()
        p = self.make()
        for d in ("projects", "agents", "commands", "skills", "plugins"):
            self.assertTrue((p.dir / d).is_symlink(), d)
            self.assertEqual(os.path.realpath(p.dir / d), os.path.realpath(self.hub / d))
        self.assertFalse((p.dir / "todos").exists(), "optional dirs are linked only when the hub has them")
        self.assertFalse((p.dir / "settings.json").is_symlink(), "files are copied, never symlinked")
        self.assertEqual(self.read_json(p.dir / "settings.json"), {"model": "opus"})
        self.assertEqual((p.dir / "CLAUDE.md").read_text(), "# shared memory\n")
        self.assertEqual((p.dir / "rules").resolve(), (self.hub / "rules").resolve())
        seeded = self.read_json(p.global_json)
        self.assertTrue(seeded["hasCompletedOnboarding"])
        self.assertEqual(seeded["theme"], "dark")
        self.assertEqual(list(seeded["projects"]), ["/work/a"])
        self.assertNotIn("oauthAccount", seeded)
        self.assertEqual(oct(os.stat(p.dir).st_mode & 0o777), "0o700")

    def test_memory_written_in_profile_lands_in_hub(self):
        p = self.make()
        mem = p.dir / "projects" / "-some-project" / "memory"
        mem.mkdir(parents=True)
        (mem / "MEMORY.md").write_text("- fact")
        self.assertEqual((self.hub / "projects" / "-some-project" / "memory" / "MEMORY.md").read_text(), "- fact")

    def test_three_way_sync(self):
        (self.hub / "settings.json").write_text(json.dumps({"model": "opus", "a": 1}))
        p = self.make()
        # only the profile changed -> goes to hub
        self.write_json(p.dir / "settings.json", {"model": "sonnet", "a": 1})
        self.assertEqual(prof.sync_files(p), ["settings.json: work -> hub"])
        self.assertEqual(self.read_json(self.hub / "settings.json")["model"], "sonnet")
        # only the hub changed -> goes to profile
        self.write_json(self.hub / "settings.json", {"model": "sonnet", "a": 2})
        prof.sync_files(p)
        self.assertEqual(self.read_json(p.dir / "settings.json")["a"], 2)
        # both changed different keys -> merged
        self.write_json(self.hub / "settings.json", {"model": "sonnet", "a": 2, "hubkey": True})
        self.write_json(p.dir / "settings.json", {"model": "haiku", "a": 2})
        out = prof.sync_files(p)
        self.assertIn("merged", out[0])
        merged = self.read_json(self.hub / "settings.json")
        self.assertEqual(merged, {"model": "haiku", "a": 2, "hubkey": True})
        self.assertEqual(self.read_json(p.dir / "settings.json"), merged)
        self.assertEqual(prof.sync_files(p), [])

    def test_text_conflict_keeps_newer_and_backs_up(self):
        (self.hub / "CLAUDE.md").write_text("v1")
        p = self.make()
        (self.hub / "CLAUDE.md").write_text("hub edit")
        os.utime(self.hub / "CLAUDE.md", (time.time() - 100, time.time() - 100))
        (p.dir / "CLAUDE.md").write_text("profile edit")
        out = prof.sync_files(p)
        self.assertIn("backup", out[0])
        self.assertEqual((self.hub / "CLAUDE.md").read_text(), "profile edit")
        backups = list((self.home / ".claude-accounts" / "backups").iterdir())
        self.assertEqual(backups[0].read_text(), "hub edit")

    def test_backups_made_in_the_same_second_are_all_kept(self):
        (self.hub / "CLAUDE.md").write_text("v1")
        a, b = self.make("a"), self.make("b")
        now = time.time()
        for path, text, age in ((self.hub, "hub edit", 300), (a.dir, "a edit", 200), (b.dir, "b edit", 100)):
            (path / "CLAUDE.md").write_text(text)
            os.utime(path / "CLAUDE.md", (now - age, now - age))
        with mock.patch("time.strftime", return_value="20260101-000000"):
            prof.sync_files(a)
            prof.sync_files(b)
        self.assertEqual((self.hub / "CLAUDE.md").read_text(), "b edit")
        self.assertEqual({p.read_text() for p in self.backups()}, {"hub edit", "a edit"})

    def edit(self, where, data, age, name="settings.json"):
        """Write a file as if it had been saved `age` seconds ago."""
        path = (where if where == self.hub else where.dir) / name
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        t = time.time() - age
        os.utime(path, (t, t))

    def test_same_setting_edited_on_both_sides_newer_wins_and_the_other_is_backed_up(self):
        self.edit(self.hub, {"model": "opus", "env": {"A": "1", "B": "1"}, "x": 1}, 900)
        p = self.make()
        # the hub is newer
        self.edit(p, {"model": "haiku", "env": {"A": "2", "B": "1"}, "x": 1, "mine": 1}, 200)
        self.edit(self.hub, {"model": "sonnet", "env": {"A": "3", "B": "1"}, "x": 1}, 100)
        out = prof.sync_files(p)
        want = {"model": "sonnet", "env": {"A": "3", "B": "1"}, "x": 1, "mine": 1}
        self.assertEqual(self.read_json(self.hub / "settings.json"), want)
        self.assertEqual(self.read_json(p.dir / "settings.json"), want)
        self.assertIn("model, env.A", out[0])
        self.assertEqual([self.read_json(b)["model"] for b in self.backups()], ["haiku"])
        # the profile is newer
        self.edit(self.hub, dict(want, model="opus"), 100)
        self.edit(p, dict(want, model="haiku"), 50)
        prof.sync_files(p)
        self.assertEqual(self.read_json(self.hub / "settings.json")["model"], "haiku")
        self.assertEqual(sorted(self.read_json(b)["model"] for b in self.backups()), ["haiku", "opus"])

    def test_an_edited_setting_beats_its_deletion(self):
        start = {"a": 1, "b": 1, "c": 1, "d": {"k": 1}}
        self.edit(self.hub, start, 900)
        p = self.make()
        self.edit(self.hub, {"a": 2, "c": 1, "d": {"k": 2}}, 100)  # a edited, b deleted, d.k edited
        self.edit(p, {"b": 2, "d": {}}, 50)  # a deleted, b edited, c deleted, d.k deleted
        prof.sync_files(p)
        self.assertEqual(self.read_json(self.hub / "settings.json"), {"a": 2, "b": 2, "d": {"k": 2}})
        self.assertEqual(self.backups(), [], "nothing was lost")

    def test_newest_of_three_edits_wins(self):
        self.edit(self.hub, {"model": "opus", "n": 0}, 900)
        a, b = self.make("a"), self.make("b")
        self.edit(self.hub, {"model": "opus", "n": 1}, 400)
        self.edit(a, {"model": "haiku", "n": 0}, 300)
        self.edit(b, {"model": "sonnet", "n": 0}, 200)
        prof.sync_files(a)  # merges, which must not make the hub's copy look newer than b's
        prof.sync_files(b)
        self.assertEqual(self.read_json(self.hub / "settings.json"), {"model": "sonnet", "n": 1})

    def test_an_edit_in_any_account_reaches_all_of_them_in_one_sync(self):
        self.edit(self.hub, {"model": "opus"}, 900)
        a, b, c = self.make("a"), self.make("b"), self.make("c")
        everyone = [Config.load().hub(), a, b, c]
        self.edit(c, {"model": "sonnet"}, 100)
        prof.prepare(a, everyone)
        self.assertEqual([self.read_json(p.dir / "settings.json")["model"] for p in everyone], ["sonnet"] * 4)
        self.assertEqual(prof.prepare(a, everyone), [])

    def test_a_file_deleted_in_the_hub_goes_from_every_account_with_a_backup(self):
        (self.hub / "projects" / "-x").mkdir()
        self.edit(self.hub, "# me\n", 900, "CLAUDE.md")
        self.edit(self.hub, {"model": "opus"}, 900)
        a, b = self.make("a"), self.make("b")
        prof.sync_all([a, b])
        (self.hub / "CLAUDE.md").unlink()
        out = prof.sync_all([a, b])
        for p in (a, b):
            self.assertFalse((p.dir / "CLAUDE.md").exists(), out)
            self.assertTrue(any(x.startswith(f"CLAUDE.md: deleted from {p.name}") for x in out), out)
            self.assertEqual(self.read_json(p.dir / "settings.json"), {"model": "opus"})
        self.assertFalse((self.hub / "CLAUDE.md").exists())
        self.assertEqual([x.read_text() for x in self.backups()], ["# me\n", "# me\n"])
        self.assertEqual(prof.sync_all([a, b]), [])
        # the same file written again in an account is new, not a leftover to delete
        self.edit(b, "# me\n", 10, "CLAUDE.md")
        prof.sync_all([a, b])
        self.assertEqual([(d / "CLAUDE.md").read_text() for d in (self.hub, a.dir, b.dir)], ["# me\n"] * 3)

    def test_a_file_deleted_on_both_sides_can_be_made_again(self):
        (self.hub / "projects" / "-x").mkdir()
        self.edit(self.hub, "# me\n", 900, "CLAUDE.md")
        p = self.make()
        for d in (self.hub, p.dir):
            (d / "CLAUDE.md").unlink()
        prof.sync_all([p])
        self.edit(p, "# me\n", 10, "CLAUDE.md")
        prof.sync_all([p])
        self.assertEqual((self.hub / "CLAUDE.md").read_text(), "# me\n")

    def test_an_edited_file_beats_its_deletion(self):
        (self.hub / "projects" / "-x").mkdir()
        self.edit(self.hub, "# me\n", 900, "CLAUDE.md")
        a, b = self.make("a"), self.make("b")
        (self.hub / "CLAUDE.md").unlink()
        self.edit(b, "# me, edited\n", 10, "CLAUDE.md")
        prof.sync_all([a, b])
        self.assertEqual([(d / "CLAUDE.md").read_text() for d in (self.hub, a.dir, b.dir)], ["# me, edited\n"] * 3)

    def test_a_file_missing_in_an_account_is_restored_not_deleted_everywhere(self):
        self.edit(self.hub, {"model": "opus"}, 900)
        a, b = self.make("a"), self.make("b")
        shutil.rmtree(a.dir)  # e.g. to start the account from scratch
        prof.create_dir(a)
        prof.sync_all([a, b])
        for d in (self.hub, a.dir, b.dir):
            self.assertEqual(self.read_json(d / "settings.json"), {"model": "opus"})

    def test_a_hub_wiped_before_cas_first_looked_is_restored_too(self):
        """Older versions kept no note of the hub, and their bases can't tell a wipe from deletions."""
        self.edit(self.hub, "# me\n", 900, "CLAUDE.md")
        (self.hub / "projects" / "-x").mkdir()
        a = self.make("a")
        prof.sync_all([a])
        (cas_home() / "hub-seen.json").unlink()
        shutil.rmtree(self.hub)
        (self.hub / "projects" / "-new").mkdir(parents=True)
        prof.sync_all([a])
        self.assertEqual((self.hub / "CLAUDE.md").read_text(), "# me\n")
        (self.hub / "CLAUDE.md").unlink()
        prof.sync_all([a])
        self.assertFalse((a.dir / "CLAUDE.md").exists(), "from then on a deletion is one")

    def test_a_replaced_hub_without_conversations_is_noticed(self):
        self.edit(self.hub, "# me\n", 900, "CLAUDE.md")
        a = self.make("a")
        shutil.rmtree(self.hub / "projects")
        (self.hub / "projects").mkdir()
        prof.sync_all([a])
        self.hub.rename(self.home / "old")
        self.hub.mkdir()
        prof.sync_all([a])
        self.assertEqual((self.hub / "CLAUDE.md").read_text(), "# me\n")

    def test_a_wiped_hub_is_restored_from_the_accounts(self):
        for how in ("gone", "empty", "restarted"):
            with self.subTest(how):
                (self.hub / "projects" / "-x").mkdir(parents=True, exist_ok=True)
                self.edit(self.hub, "# me\n", 900, "CLAUDE.md")
                self.edit(self.hub, {"model": "opus"}, 900)
                (self.hub / "commands").mkdir(exist_ok=True)
                (self.hub / "commands" / "mine.md").write_text("x")
                a = self.make("a")
                prof.sync_all([a])
                shutil.rmtree(self.hub)
                if how != "gone":
                    self.hub.mkdir()
                if how == "restarted":
                    (self.hub / "projects" / "-new").mkdir(parents=True)
                    self.edit(self.hub, {"theme": "dark"}, 0)
                out = prof.prepare(a, [a])
                self.assertTrue(any("wiped or replaced" in x for x in out), out)
                self.assertEqual((self.hub / "CLAUDE.md").read_text(), "# me\n")
                self.assertEqual(self.read_json(self.hub / "settings.json")["model"], "opus")
                self.assertEqual((a.dir / "CLAUDE.md").read_text(), "# me\n")
                self.assertTrue((a.dir / "projects").is_symlink())

    def test_a_missing_hub_deletes_nothing_even_if_claude_never_ran_there(self):
        self.edit(self.hub, "# me\n", 900, "CLAUDE.md")
        a = self.make("a")
        shutil.rmtree(self.hub)
        prof.sync_all([a])
        self.assertEqual((a.dir / "CLAUDE.md").read_text(), "# me\n")
        self.assertEqual((self.hub / "CLAUDE.md").read_text(), "# me\n")

    def test_a_linked_hub_file_is_synced_through_its_link(self):
        dotfiles = self.home / "dotfiles"
        dotfiles.mkdir()
        (dotfiles / "CLAUDE.md").write_text("v1")
        (self.hub / "projects" / "-x").mkdir()
        (self.hub / "CLAUDE.md").symlink_to(dotfiles / "CLAUDE.md")
        p = self.make()
        self.edit(p, "v2", -10, "CLAUDE.md")
        prof.sync_files(p)
        self.assertTrue((self.hub / "CLAUDE.md").is_symlink())
        self.assertEqual((dotfiles / "CLAUDE.md").read_text(), "v2")
        (dotfiles / "CLAUDE.md").rename(dotfiles / "away")  # e.g. on a disk that isn't mounted
        self.assertIn("points to a missing file", prof.sync_files(p)[0])
        self.assertEqual((p.dir / "CLAUDE.md").read_text(), "v2")
        self.assertTrue((self.hub / "CLAUDE.md").is_symlink())

    def test_real_dir_in_profile_is_merged_into_hub(self):
        p = self.make()
        (p.dir / "agents").unlink()
        (p.dir / "agents").mkdir()
        (p.dir / "agents" / "mine.md").write_text("agent")
        (self.hub / "agents" / "hub.md").write_text("hub agent")
        prof.ensure_links(p)
        self.assertTrue((p.dir / "agents").is_symlink())
        self.assertEqual(sorted(x.name for x in (self.hub / "agents").iterdir()), ["hub.md", "mine.md"])

    def test_mcp_sync_never_touches_unreadable_config(self):
        p = self.make()
        data = self.read_json(p.global_json)
        data["mcpServers"] = {"own": {"command": "y"}}
        data["oauthAccount"] = {"accountUuid": "acct-work"}
        self.write_json(p.global_json, data)
        hub = self.read_json(self.hub_json)
        hub["mcpServers"]["new"] = {"command": "z"}
        self.write_json(self.hub_json, hub)
        self.assertIn("new", prof.sync_mcp(p))
        after = self.read_json(p.global_json)
        self.assertEqual(set(after["mcpServers"]), {"own", "hubsrv", "new"})
        self.assertEqual(after["oauthAccount"]["accountUuid"], "acct-work")
        p.global_json.write_text("{broken")
        self.assertIsNone(prof.sync_mcp(p))
        self.assertEqual(p.global_json.read_text(), "{broken")

    def servers(self, path, **changes):
        """Set (or with None, remove) MCP servers in a .claude.json; returns their names."""
        data = self.read_json(path)
        for name, v in changes.items():
            if v is None:
                del data["mcpServers"][name]
            else:
                data["mcpServers"][name] = v
        self.write_json(path, data)
        return sorted(data["mcpServers"])

    def test_a_removed_mcp_server_goes_from_the_accounts_but_their_own_stay(self):
        p = self.make()  # copies hubsrv
        self.servers(p.global_json, own={"command": "mine"})
        self.servers(self.hub_json, two={"command": "2"}, three={"command": "3", "env": {"KEY": "secret"}})
        prof.sync_mcp(p)
        self.servers(p.global_json, two={"command": "2", "args": ["edited here"]})
        self.servers(self.hub_json, hubsrv=None, two=None, three=None)  # Claude Code leaves "mcpServers": {}
        out = prof.sync_mcp(p)
        self.assertIn("-hubsrv, three", out)
        self.assertEqual(self.servers(p.global_json), ["own", "two"], "added or edited in the account: kept")
        saved = self.backups()
        self.assertEqual([self.read_json(b) for b in saved],
                         [{"hubsrv": {"command": "x"}, "three": {"command": "3", "env": {"KEY": "secret"}}}])
        self.assertEqual(oct(saved[0].stat().st_mode & 0o777), "0o600")
        self.assertIsNone(prof.sync_mcp(p))
        base = self.home / ".claude-accounts" / "sync-base" / "work" / "mcp.json"
        self.assertNotIn("secret", base.read_text())

    def test_a_missing_or_new_claude_json_removes_no_mcp_server(self):
        p = self.make()
        data = self.read_json(self.hub_json)
        del data["mcpServers"]
        for text in (None, "{half", json.dumps(data)):
            self.hub_json.unlink() if text is None else self.hub_json.write_text(text)
            self.assertIsNone(prof.sync_mcp(p))
            self.assertEqual(self.servers(p.global_json), ["hubsrv"], text)

    def test_an_mcp_server_edited_in_the_account_is_backed_up_before_the_hub_copy_replaces_it(self):
        p = self.make()
        self.servers(self.hub_json, hubsrv={"command": "newer"})
        self.assertIn("synced", prof.sync_mcp(p))
        self.assertEqual(self.backups(), [], "only cas's own copy was replaced")
        self.servers(p.global_json, hubsrv={"command": "edited here"})
        self.assertIn("backup", prof.sync_mcp(p))
        self.assertEqual(self.read_json(p.global_json)["mcpServers"], {"hubsrv": {"command": "newer"}})
        self.assertEqual([self.read_json(b) for b in self.backups()], [{"hubsrv": {"command": "edited here"}}])

    def test_env_and_current_profile(self):
        p = self.make()
        cfg = Config.load()
        cfg.put(p)
        env = p.env({"CLAUDE_CONFIG_DIR": "/elsewhere", "PATH": "/bin"})
        self.assertEqual(env["CLAUDE_CONFIG_DIR"], str(p.config_dir))
        self.assertEqual(cfg.current(env).name, "work")
        self.assertNotIn("CLAUDE_CONFIG_DIR", cfg.hub().env({"CLAUDE_CONFIG_DIR": "/x"}))
        self.assertEqual(cfg.current({}).name, "default")
        self.assertIsNone(cfg.current({"CLAUDE_CONFIG_DIR": "/not/a/profile"}))


if __name__ == "__main__":
    unittest.main()
