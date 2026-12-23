# Client config examples

These files are starting points, not universal configs. Replace
`/path/to/ai-native-browser` (or `C:\path\to\ai-native-browser`) with the
absolute path to your checkout before using them.

- `claude-desktop.json` - merge the `mcpServers` object into
  `%APPDATA%\Claude\claude_desktop_config.json`.
- `roo-cline.json` - paste into the Roo Code or Cline MCP settings. The
  approval key is `autoApprove` in some versions and `alwaysAllow` in others;
  leaving the list empty requires approval for every call.
- `continue.yaml` - merge into Continue's `config.yaml`. Forward slashes avoid
  YAML escaping on Windows.
- `http-token.json` - for a client that accepts a URL and headers. Start the
  server with `uv run weblens serve --http --token "..."` and use the same token.

See [`../../README.md`](../../README.md) and
[`../../docs/BROWSER.md`](../../docs/BROWSER.md) for server flags, profiles and
troubleshooting.
