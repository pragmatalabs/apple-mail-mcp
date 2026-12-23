"""Regression tests for the security hardening pass."""

import inspect
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from apple_mail_mcp import core, paths
from apple_mail_mcp.tools import analytics, compose, inbox, manage, raw_source

ROOT = Path(__file__).parent.parent
on_macos = unittest.skipUnless(sys.platform == "darwin", "requires macOS")


class TempHomeTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = os.path.realpath(tmp.name)
        env = patch.dict(os.environ, {"HOME": self.home})
        env.start()
        self.addCleanup(env.stop)
        for name in (paths.WRITE_DIRS_ENV, paths.ATTACH_DIRS_ENV):
            os.environ.pop(name, None)

    def make(self, rel):
        path = os.path.join(self.home, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        Path(path).write_text("x")
        return path


class PathAliasTests(TempHomeTestCase):
    def assertBlocked(self, path):
        self.assertIsNotNone(paths.validate_read_path(path)[1], path)
        self.assertIsNotNone(paths.validate_write_path(path)[1], path)

    def test_data_volume_alias_is_the_same_home(self):
        self.make(".ssh/id_test")
        for prefix in ("/System/Volumes/Data", "/system/volumes/DATA"):
            self.assertBlocked(f"{prefix}{self.home}/.ssh/id_test")

    @on_macos
    def test_inode_paths_are_refused(self):
        self.make(".ssh/id_test")
        info = os.stat(self.home)
        self.assertBlocked(f"/.vol/{info.st_dev}/{info.st_ino}/.ssh/id_test")

    def test_device_and_fork_paths_are_refused(self):
        self.assertBlocked("/dev/fd/3")
        self.assertBlocked(self.make("Documents/a.txt") + "/..namedfork/rsrc")


class DenylistTests(TempHomeTestCase):
    def test_more_secrets_cannot_be_attached(self):
        for rel in ("Documents/app/.env.local", ".zsh_history", ".claude.json",
                    "Library/Messages/chat.db", "Library/Mail/V10/x.emlx",
                    "Documents/server.pem", "Backup/id_ed25519", "Documents/p.kdbx"):
            with self.subTest(rel=rel):
                self.assertIsNotNone(paths.validate_read_path(self.make(rel))[1])

    def test_dotenv_templates_and_keynote_files_can(self):
        for rel in ("Documents/app/.env.example", "Documents/deck.key"):
            with self.subTest(rel=rel):
                self.assertIsNone(paths.validate_read_path(self.make(rel))[1])

    def test_more_code_locations_cannot_be_written(self):
        for path in ("/Applications/X.app/Contents/MacOS/X",
                     "/opt/homebrew/lib/python3.12/site-packages/x.pth",
                     "~/Applications/X.app/x", "~/Documents/p/.claude/settings.json",
                     "~/Documents/p/.mcp.json", "~/Documents/p/.husky/pre-commit",
                     "~/Documents/p/.vscode/tasks.json",
                     "~/Documents/p/.git/modules/sub/hooks/post-checkout",
                     core.__file__, os.path.join(sys.prefix, "x.pth")):
            with self.subTest(path=path):
                self.assertIsNotNone(paths.validate_write_path(path)[1])


class OverwriteTests(TempHomeTestCase):
    def save(self, path, **kwargs):
        with patch.object(manage, "run_applescript", return_value="ok") as run:
            result = manage.save_email_attachment(
                "Work", "Invoice", "a.pdf", path, **kwargs)
        return result, run

    def test_attachment_never_replaces_a_file_by_default(self):
        path = self.make("Documents/a.pdf")
        result, run = self.save(path)
        self.assertIn("already exists", result)
        run.assert_not_called()
        self.assertEqual(self.save(path, overwrite=True)[0], "ok")

    def test_attachment_rejects_a_folder(self):
        os.makedirs(os.path.join(self.home, "Documents"))
        self.assertIn("is a folder", self.save("~/Documents", overwrite=True)[0])

    def draft(self, **kwargs):
        with patch.object(compose, "run_applescript", return_value=""):
            return compose.create_rich_email_draft(
                "Work", "Hi", text_body="b", open_in_mail=False, **kwargs)

    def test_rich_draft_output(self):
        self.assertIn(".eml", self.draft(output_path="~/run.command"))
        self.assertFalse(os.path.exists(os.path.join(self.home, "run.command")))
        path = self.make("Documents/x.eml")
        self.assertIn("already exists", self.draft(output_path=path))
        self.assertEqual(Path(path).read_text(), "x")

    def test_rich_draft_is_private(self):
        self.draft()
        folder = Path(self.home, "Library/Caches/apple-mail-mcp/rich-drafts")
        self.assertEqual((folder / "Hi.eml").stat().st_mode & 0o777, 0o600)
        self.assertEqual(folder.stat().st_mode & 0o777, 0o700)


class ExportTests(TempHomeTestCase):
    def export(self, **kwargs):
        with patch.object(analytics, "run_applescript", return_value="ok") as run:
            result = analytics.export_emails("Work", **kwargs)
        return result, run

    def test_format_cannot_carry_a_path(self):
        for scope in ("single_email", "entire_mailbox"):
            result, run = self.export(
                scope=scope, subject_keyword="x", format="/../../.zshrc")
            self.assertTrue(result.startswith("Error: Invalid format"), result)
            run.assert_not_called()

    def test_mailbox_export_uses_a_fresh_folder(self):
        os.makedirs(os.path.join(self.home, "Desktop", "a-b_export"))
        _, run = self.export(scope="entire_mailbox", mailbox="a/b")
        self.assertIn('Desktop/a-b_export_2"', run.call_args[0][0])

    def test_html_is_escaped_before_it_is_used(self):
        for scope in ("single_email", "entire_mailbox"):
            _, run = self.export(scope=scope, subject_keyword="x", format="html")
            script = run.call_args[0][0]
            self.assertLess(script.index("&lt;"), script.index("<h2>"))
            self.assertNotIn('"<hr>" & messageContent', script)


@on_macos
class SnippetBehaviourTests(unittest.TestCase):
    """Run the generated AppleScript itself; none of this touches Mail."""

    def run_script(self, script):
        done = subprocess.run([core.OSASCRIPT, "-"], input=script, text=True,
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.rstrip("\n")

    def test_html_escape(self):
        out = self.run_script(
            'set v to "<script>a&b</script>"\n' + core.html_escape_script("v") + "return v")
        self.assertEqual(out, "&lt;script&gt;a&amp;b&lt;/script&gt;")

    def test_separator_cannot_be_forged(self):
        out = self.run_script(
            'set v to "Hi|||boss@example.com|||x" & linefeed & "y"\n'
            + core.sanitize_field_script("v") + "return v")
        self.assertEqual(out, "Hi boss@example.com x y")

    def test_escaped_strings_stay_strings(self):
        for text in ('" & (do shell script "echo pwned") & "', "a\\", 'x\\" & 1 & "'):
            out = self.run_script(f'return "{core.escape_applescript(text)}"')
            self.assertEqual(out, text)


class SafeDefaultTests(unittest.TestCase):
    def test_sending_is_opt_in(self):
        for tool in (compose.compose_email, compose.forward_email):
            self.assertEqual(inspect.signature(tool).parameters["mode"].default, "draft")
        self.assertIs(
            inspect.signature(compose.reply_to_email).parameters["send"].default, False)

    def test_keystrokes_need_mail_in_front(self):
        done = subprocess.CompletedProcess([], 0, b"ok", b"")
        calls = (
            lambda: compose.compose_email("W", "a@b.c", "s", "b", mode="send", body_html="<p>b</p>"),
            lambda: compose.reply_to_email("W", "s", "b", mode="send"),
            lambda: compose.forward_email("W", "a@b.c", "s", message="m", mode="send"),
        )
        for call in calls:
            with patch.object(compose.subprocess, "run", return_value=done) as run, \
                    patch.object(compose, "run_applescript", return_value=""):
                call()
            script = run.call_args.kwargs["input"].decode()
            guard = 'if not (frontmost of process "Mail") then'
            first_key = min(i for i in (script.find("key code 48"), script.find('keystroke "v"')) if i > 0)
            self.assertLess(script.index(guard), first_key)

    def test_html_compose_restores_clipboard_on_any_error(self):
        done = subprocess.CompletedProcess([], 1, b"", b"not allowed to send keystrokes. (1002)")
        with patch.object(compose.subprocess, "run", return_value=done) as run, \
                patch.object(compose, "run_applescript", return_value=""):
            result = compose.compose_email("W", "a@b.c", "s", "b", body_html="<p>b</p>")
        self.assertIn("Accessibility", result)
        script = run.call_args.kwargs["input"].decode()
        handler = script.index("on error errMsg number errNum")
        self.assertLess(script.index("\ntry\n"), script.index("make new outgoing message"))
        self.assertLess(script.index('keystroke "s"'), handler)
        self.assertIn("setString:oldClip", script[handler:script.index("end try", handler)])

    def test_raw_source_never_scans_a_large_mailbox_for_an_id(self):
        with patch.object(raw_source, "run_applescript", return_value="x") as run:
            raw_source.get_email_source("W", message_id="227855")
            direct = run.call_args.args[0]
            raw_source.get_email_source("W", message_id="<a@b>")
            header = run.call_args.args[0]
        self.assertIn("«class mssg» id 227855", direct)
        self.assertNotIn("whose message id", direct)
        self.assertLess(header.index("too large"), header.index("whose message id"))

    def test_reply_by_message_id(self):
        done = subprocess.CompletedProcess([], 0, b"ok", b"")
        with patch.object(compose.subprocess, "run", return_value=done) as run, \
                patch.object(compose, "run_applescript", return_value=""):
            compose.reply_to_email("W", reply_body="b", mode="send", message_id="77")
            self.assertIn("id 77 of inboxMailbox", run.call_args.kwargs["input"].decode())
            run.reset_mock()
            for bad in ({"message_id": "7 or true"}, {}, {"subject_keyword": "x", "reply_body": ""}):
                args = {"reply_body": "b", **bad}
                self.assertTrue(compose.reply_to_email("W", **args).startswith("Error:"))
            run.assert_not_called()

    def test_refused_attachment_leaves_no_temp_file(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(tempfile, "tempdir", tmp), \
                patch.object(compose, "run_applescript", return_value=""):
            result = compose.reply_to_email("W", "s", "secret", attachments="~/.ssh/id_rsa")
            self.assertTrue(result.startswith("Error:"), result)
            self.assertEqual(os.listdir(tmp), [])

    def test_ambiguous_draft_subject_is_refused(self):
        for action in ("send", "delete"):
            with patch.object(compose, "run_applescript", return_value="ok") as run:
                compose.manage_drafts("W", action, draft_subject="Hi")
                self.assertIn("(count of draftMatches) > 1", run.call_args[0][0])
                compose.manage_drafts("W", action, draft_id="5")
                self.assertNotIn("draftMatches", run.call_args[0][0])

    def test_non_ascii_digits_are_not_ids(self):
        self.assertEqual(core.normalize_message_ids(["1", "\u00b2", "\uff17"]), ["1"])


class SupplyChainTests(unittest.TestCase):
    def test_dashboard_loads_nothing_remote(self):
        html = (ROOT / "plugin/ui/templates/dashboard.html").read_text()
        self.assertNotIn("https://", html)
        self.assertNotIn("<script src", html)
        self.assertIn("default-src 'none'", html)

    def test_plugin_runs_the_bundled_code(self):
        manifest = json.loads((ROOT / "plugin/.claude-plugin/plugin.json").read_text())
        args = manifest["mcpServers"]["apple-mail"]["args"]
        self.assertIn("${CLAUDE_PLUGIN_ROOT}/apple_mail_mcp.py", args)

    def test_actions_are_pinned_to_commits(self):
        for workflow in (ROOT / ".github/workflows").glob("*.yml"):
            for line in workflow.read_text().splitlines():
                if "uses:" in line:
                    self.assertRegex(line, r"@[0-9a-f]{40} # ")


if __name__ == "__main__":
    unittest.main()
