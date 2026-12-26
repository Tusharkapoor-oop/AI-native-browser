# Client config examples

These files are starting points, not universal configs. The absolute path in
each file points at this checkout; change it if you move the project.

- `claude-desktop.json` - merge the `mcpServers` object into
  `%APPDATA%\Claude\claude_desktop_config.json`.
- `roo-cline.json` - paste into the Roo Code or Cline MCP settings. The
  approval key is `autoApprove` in some versions and `alwaysAllow` in others;
  leaving the list empty requires approval for every call.
- `continue.yaml` - merge into Continue's `config.yaml`. Forward slashes avoid
  YAML escaping on Windows.
- `http-token.json` - for a client that accepts a URL and headers. Start the
  server with `uv run weblens serve --http --token "..."` (or `weblens tray`,
  which prints a one-time key) and use the same token.
- `browser-local-llm.json` - stdio config that turns the browser tools on
  (`serve --profile full` plus `WEBLENS_BROWSER_AGENT_ENABLED=true`) for a
  desktop client driving a local model. Without those the four read-only core
  tools and the four research skill prompts are all the client sees.

## Skills and local models

Once the client is connected, the built-in playbooks are available as MCP
prompts (`prompts/list` / `prompts/get`). Browser prompts appear only when the
browser surface is actually available. For a local model that cannot read MCP
prompts, print a playbook and paste it into the system prompt instead:

```bash
weblens skills                      # list all 18 playbooks
weblens skills browser_scroll_long_page
```

To watch what the model does, run `weblens tray` on Windows (tray icon +
loopback live activity dashboard at `http://127.0.0.1:8765/browser`, opening
without sign-in) or `weblens serve --http --profile full` with
`WEBLENS_BROWSER_DASHBOARD_ENABLED=true` and an API key.

See [`../../README.md`](../../README.md),
[`../../docs/BROWSER.md`](../../docs/BROWSER.md) and
[`../../docs/SKILLS.md`](../../docs/SKILLS.md) for server flags, profiles,
skills and troubleshooting.
