# Privacy Policy

_Last updated: 2026-12-22_

Apple Mail MCP (`mcp-apple-mail`) is an open-source MCP server that runs
entirely on your Mac. It has no backend, no accounts and no analytics.

## What it accesses

- **Your Apple Mail data**, through Mail.app's AppleScript interface: account
  names and addresses, mailboxes, message headers, bodies and attachments.
  It reads only what a tool call asks for.
- **Files you name**: attachments you save, emails you export and rich drafts
  you create are written to the paths you give. A path guard blocks writes to
  sensitive locations (dotfiles, SSH keys, launch agents and similar).
- **One lock file** at
  `~/Library/Application Support/apple-mail-mcp/mail_automation.lock`, used
  to keep Mail.app automation calls from overlapping. It holds no mail data.
- **Saved context**, only for mail accounts you turn on with `setup_context`:
  sender, subject, date, mailbox and read status, facts you ask to save, and
  the text of emails you choose to keep. It is stored in
  `~/Library/Application Support/apple-mail-mcp/context`, readable only by you.
- **Optional preferences** you set in the `USER_EMAIL_PREFERENCES`
  environment variable, passed to your AI assistant with tool results.

## Where data goes

- The server itself makes **no network requests** and sends nothing to the
  author or any third party.
- Tool results are returned to the **MCP client you run** (for example
  Claude Code, Claude Desktop or Codex). That client may send them to its AI
  model provider under that provider's own privacy policy.
- If you turn on iCloud or Google Drive for saved context, `sync_context` writes
  email details and facts, **never email text**, to a `MailContext` folder there.
  Apple or Google then stores them under your account. Both are off by default.
- Email leaves your Mac only when a tool sends it on your behalf
  (`compose_email`, `reply_to_email`, `forward_email`, `manage_drafts` with
  `send`), through your own Mail.app account, to the recipients you set.
  `synchronize_account` asks Mail.app to check your own mail server.
  Starting the server with `--read-only` disables sending.

## Retention

Nothing is kept between calls apart from the lock file, saved context (until
you remove it with `forget_context` or delete its folders), any files you
explicitly save or export, and rich drafts: `create_rich_email_draft` leaves
its `.eml` files in `~/Library/Caches/apple-mail-mcp/rich-drafts` (readable
only by you) until you delete them.

## Your control

Mail.app access requires your approval in **System Settings > Privacy &
Security > Automation**, and you can revoke it there at any time. Removing
the plugin or server stops all access.

## Contact

Questions or concerns: open an issue at
<https://github.com/patrickfreyer/apple-mail-mcp/issues>.
