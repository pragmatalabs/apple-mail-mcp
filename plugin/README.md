# Apple Mail MCP plugin

Lets your AI assistant work with Apple Mail on your Mac: search and read
email, triage the inbox, draft and send replies, organize mailboxes, save
attachments and analyze mail. It includes 28 MCP tools and an Email
Management skill (also available as `/email-management`).

## Requirements

- macOS with Apple Mail set up and at least one account
- [uv](https://docs.astral.sh/uv/)
- On first use, approve the Automation prompt so the server can control Mail.app

## What it runs

The plugin starts one local MCP server over stdio:

```
uv run --no-project --with-requirements requirements.txt apple_mail_mcp.py
```

This is the server code in this folder, not the `mcp-apple-mail` package on
PyPI (that is the upstream project). On first launch `uv` downloads the
dependencies locked in `requirements.txt` from PyPI. After that, the server runs on your Mac and talks
only to Mail.app through AppleScript. It makes no network requests of its
own. Email leaves your Mac only when you ask a tool to send it.

## Safety

- Every tool is labelled read-only, local write, or sends mail (MCP
  `readOnlyHint` / `destructiveHint` / `openWorldHint`), so your client can
  ask before anything irreversible.
- Bulk and destructive tools need explicit filters, and emptying the trash
  needs explicit confirmation.
- Compose, reply and forward save a draft unless `mode="send"` is passed.
- File-writing tools refuse sensitive paths (dotfiles, SSH keys, launch agents)
  and never replace an existing file unless told to.

## Privacy

See the [Privacy Policy](https://github.com/patrickfreyer/apple-mail-mcp/blob/main/PRIVACY.md).
No data is collected by the author.

## Docs and support

Full tool reference, configuration and troubleshooting:
<https://github.com/patrickfreyer/apple-mail-mcp>. Report issues at
<https://github.com/patrickfreyer/apple-mail-mcp/issues>.

## License

MIT, see [LICENSE](LICENSE).
