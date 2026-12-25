# Job Agent: notes for Claude Code

## Setting it up for someone
Follow README.md, section "Set up with Claude Code", in order: tools (uv, ollama, tectonic, Chrome),
`uv sync`, `uv run job-agent setup`, the quick test, the Ollama model sized to the Mac's memory, the
`.env` lines, then `uv run job-agent dashboard` (http://127.0.0.1:8770). Check each step's output before
the next; stop and ask if one fails. Leave the Claude sign-in, resume upload and profile to the person.

## Rules
- Never press Submit or submit an application for the person; never skip the review page. The person
  presses **Submit application** for every one.
- Never solve or work around CAPTCHAs; never scrape LinkedIn.
- `profile/`, `data/` and `.env` hold personal data: they are gitignored. Never commit them, never paste
  their contents into issues or outside services.
- Don't commit or push unless asked.

## Working on the code
- Tests: `uv run pytest -q` (about 8 minutes, no model calls). Quick: `uv run pytest -q tests/test_systems.py`.
- Map of the code and every setting: docs/GUIDE.md.
