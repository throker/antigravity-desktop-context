# antigravity-desktop-context

A **Context Usage** side panel for the **Antigravity 2.0 desktop app**, based on the Antigravity CLI's `/context` command.

> **Fork Notice (`throker/antigravity-desktop-context`)**: Forked from [`dimitr-io/antigravity-desktop-context`](https://github.com/dimitr-io/antigravity-desktop-context) specifically to improve **macOS compatibility** and fix runtime errors encountered during real-world usage. These changes **should work on Windows too** (using cross-platform Python standard library paths and `file:///` URIs), though this fork's modifications have only been tested directly on macOS:
> - **macOS Python 3.9 compatibility:** Adds `from __future__ import annotations` so macOS `/usr/bin/python3` (Xcode Command Line Tools 3.9.x, which precedes Homebrew in Antigravity's GUI `PATH`) runs cleanly alongside Python 3.10+.
> - **SQLite WAL idle/checkpoint error fixes:** Falls back from `mode=ro` to `mode=ro&immutable=1` when an idle or restarted conversation database has no `-wal`/`-shm` files, and falls back to an isolated temporary copy if a non-empty `-wal` exists without `-shm`—fixing `sqlite3.OperationalError: unable to open database file`.

In contrast to other context monitors, which estimate usage from the conversation's transcript (roughly one token per four characters) and sort it into categories of their own, this panel reads the token breakdown that Antigravity records for every model call, the same data the CLI's `/context` uses. The accounting is ported from the CLI binary itself, so the categories, totals, checkpoints and files match `agy /context` on the same conversation, and the context window and model name come live from the app's model catalog.

![Context Usage side panel running inside the Antigravity 2.0 desktop app on macOS](docs/img/macos-panel.png)

![The agy CLI's built-in /context next to the Context Usage panel in the Antigravity 2.0 desktop app, on the same conversation](docs/img/cli-vs-panel.png)

## Installation

Requires the Antigravity 2.0 desktop app and Python 3 on your `PATH` (`python`, `py` or `python3`; tested on Python 3.9+ and 3.15).

### Recommended: Have Antigravity Install, Test & Verify It For You

Rather than installing manually, **it is recommended that you ask your Antigravity client to install, test, and verify the plugin for you**—for example:

> *"Install the `https://github.com/throker/antigravity-desktop-context` plugin into `~/.gemini/config/plugins/desktop-context`, audit it, run its unit tests to verify Python compatibility on my machine, and confirm Antigravity discovers it."*

> **Important (macOS):** At least on macOS, **fully quitting (`Cmd+Q`) and restarting Antigravity is required** after installation before the **Context Usage** side panel will boot and work properly (toggling the plugin off/on alone is not enough on first install).

### Manual Installation

1. Clone this repository into your Antigravity plugins folder:

   ```bash
   # macOS / Linux
   git clone https://github.com/throker/antigravity-desktop-context.git ~/.gemini/config/plugins/desktop-context
   ```

   ```powershell
   # Windows (PowerShell)
   git clone https://github.com/throker/antigravity-desktop-context.git "$HOME\.gemini\config\plugins\desktop-context"
   ```

2. **Fully quit and restart Antigravity**, then open **Customizations → Installed** and verify **Context Usage** is enabled.
3. Open a conversation and select **Context Usage** in the right-side panel.

To update, run `git pull` inside that folder, then toggle the plugin off and on (or restart Antigravity).

## What it shows

The report follows the CLI's `/context` (`cli/model.ContextModel` in agy 1.4.4), ported from the CLI binary:

- **Header**: model name, used/limit tokens and percentage.
- **Usage grid**: each dot is 1% of the context window. Segments, in order: system (prompt + tools + overhead), user messages, agent responses, tool calls, customizations, then free space. Every non-empty segment gets at least one dot.
- **Token usage**: `User messages`, `Agent responses` and `Tool calls` always show; `System messages`, `System prompt`, `System tools`, `System overhead`, `Rules`, `Skills`, `Subagents`, `Legacy workflows`, `Workflows`, `Plugins` and `MCP tools` show only when non-zero. Then `Free space`, and the `Checkpoint buffer` (tokens in checkpoint steps, not counted in usage).
- **Before the first reply, or right after a compaction**: per-step estimates, like the CLI ("Estimated usage (awaiting generation)" / "Estimated after compaction · updates next turn").
- **Checkpoints**: the active checkpoint and how many older ones were summarized.
- **Files**: knowledge and artifact files written by the agent, skill files it opened (with the tokens those steps cost), and the auto-loaded system folders, including the workspace's `.agents/` folders.


## How it works

```
plugin.json               plugin manifest
sidecars/context/
  sidecar.json            registers the side panel (runs main.mjs with Antigravity's Node)
  main.mjs                backend: serves the panel and /api/report
  index.html              the panel (inline CSS and JS)
  context_report.py       the parser
tests/                    parser tests
```

- The panel gets the open conversation's ID and workspace folders from Antigravity's sidecar bridge and asks the backend for a report every 3 seconds.
- The backend runs `context_report.py --json` on the conversation's database (`~/.gemini/antigravity/conversations/<id>.db`, opened read-only), but only when the database has changed. Otherwise it returns the cached report.
- On startup and every 10 minutes, the backend asks the app's language server for its model catalog (`GetAvailableModels`), so the context window and model name come from the app, like in the CLI. If that call fails, the parser falls back to a built-in table (Gemini 1,048,576 · Claude 5.5 1,000,000 · Claude 4.6 250,000 · GPT-OSS 131,072 tokens).

The context window shown is the model's native window, as in the CLI. Each request also has a smaller budget (usually 256,000 tokens): once a conversation passes it, the app trims older history even though the window is larger ([details](https://github.com/lmxxf/antigravity-context-fix)). The parser's `--json` output reports it as `request_budget_tokens`.

## Command line and testing

The parser also runs on its own. It prints the CLI's text report:

```bash
# The most recently active desktop conversation
python sidecars/context/context_report.py

# A specific conversation, with its workspace
python sidecars/context/context_report.py --conversation-id <uuid> --workspace /path/to/workspace

# Any conversation database, e.g. one from the agy CLI; --json for structured output
python sidecars/context/context_report.py --db ~/.gemini/antigravity-cli/conversations/<uuid>.db
```

The test suite needs only the Python standard library. It builds synthetic conversation databases and checks the report end to end:

```bash
python -m unittest discover tests
```

To compare against the real CLI, open a conversation in `agy`, run `/context`, then run the parser with `--db` on the same conversation. The CLI logs the open conversation's ID in `~/.gemini/antigravity-cli/cli.log`, on the latest `Starting conversation update stream for <uuid>` line. The categories, totals, checkpoints and file lists should match.

## License

[MIT](LICENSE)
