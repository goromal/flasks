# Assistant explorations

Choose **Explore separately** in a main conversation and enter a topic or paste
an excerpt. The new conversation inherits the current Claude/Codex history;
wait for the current response to finish before starting one for a complete
snapshot. Subsequent messages stay in their own conversations.

Explorations appear under their parent in the session list. Wide screens show
the parent beside the exploration; drag the parent's lower-right resize handle
to adjust its width. Narrow screens show one conversation with a compact back/topic row; the **⋯**
menu contains takeaway, keep, and done actions.
Returning to the main conversation preserves its terminal and message draft.

- **Main conversation** returns without ending the exploration.
- **Bring back takeaway** accepts text and appends it to the parent's draft.
  Review and send it yourself; this never submits a message automatically.
- **Keep as conversation** moves the exploration into the main session list.
- **Done** ends its running process and removes it from this UI. Copy any
  takeaway first. This does not delete the CLI's saved transcript or undo work.

All conversations share the second-brain checkout and connected tools. The
initial exploration prompt requests discussion only unless you explicitly ask
for action; this is an instruction, not a tool-permission boundary. Closing a
browser or returning to the parent leaves the exploration running. Active
explorations resume after a reboot once their native child ID has been recorded.
A launch failure is shown in its terminal; end that exploration and retry.

Native forks stay within the parent's agent type. This version forks the current
conversation, not a selected historical message, and supports one level of
explorations. If a parent ends, its children remain accessible separately.

## Checks

Run `python -m unittest discover -s assistant_ui/tests` with Flask and Werkzeug.
The optional `assistant_ui/tests/browser_explorations.py` requires Python
Playwright and Chromium; it tests desktop/mobile navigation, retained terminals
and drafts, takeaway transfer without sending, and promotion using a mock API.
The Nix launcher integration check lives in
`anixpkgs/pkgs/nixos/tests/agent-session-keeper.py` and uses real tmux with agent
stubs, without provider calls.
