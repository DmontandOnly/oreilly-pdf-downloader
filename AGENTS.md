# AGENTS.md — Shared AI Project Rules & Workflow

## 1. Project Context & Tech Stack
- **Project:** `oreilly-pdf-downloader` (O'Reilly PDF Downloader & local File-to-PDF Converter)
- **Primary Languages:** Python 3.10+, Windows Batch
- **Frameworks & Tools:** `requests`, `selenium`, `pypdf`, `fpdf2` (with `Pillow`), headless Chrome, optional LibreOffice (`soffice`) for `.docx`
- **Build / Test Commands:**
  - Install: `pip install -r requirements.txt`
  - Test: `python -m unittest discover -s tests -v`
  - Compile check: `python -m py_compile oreilly_downloader.py file_converter.py tests/test_oreilly_downloader.py tests/test_file_converter.py`

## 2. Core Coding Standards (All Agents)
- **Minimal Diffs:** Only modify files directly relevant to the requested task. Do not refactor unrelated modules or change formatting outside touched lines.
- **Explicit Error Handling:** Never silently swallow exceptions. Return descriptive errors and validate external inputs at boundaries.
- **Security & Secrets:** Never hardcode API keys, tokens, or credentials. Always read secrets from `.env` or environment variables.
- **Dependencies:** Do not add new third-party packages without explicitly explaining why existing dependencies cannot solve the problem.

## 3. Role Boundaries & Handoff Protocol
- **Claude (Planner / Architect via Desktop MCP):**
  - Read existing files and write implementation specs to `PLAN.md`.
  - Break tasks into small, verifiable steps with clear acceptance criteria.
  - Do NOT bulk-edit source files unless explicitly asked for a targeted patch.
- **Antigravity / `agy` + Gemini (Primary Builder):**
  - Read `PLAN.md` before writing code and execute tasks step-by-step.
  - Run build, lint, and test commands in the terminal after making changes.
  - Summarize changes and open/update GitHub Pull Requests via GitHub MCP.
- **GitHub Copilot (Inline Editor & PR Reviewer):**
  - Match existing naming conventions, types, and local file patterns for inline completions.
  - When reviewing PRs, flag security flaws, edge-case bugs, and violations of Section 2.

## 4. Verification Before Completion
Before marking any task complete or opening a PR:
1. Ensure the project builds cleanly with zero new compiler or linter warnings.
2. Run the test suite and confirm all existing and new tests pass.
3. Update `PLAN.md` checkboxes (`[x]`) to reflect completed work.

## 5. Additional Multi-Agent Guardrails
- **Ask Before Guessing:** If requirements or edge cases are ambiguous, ask 2-3 concise questions instead of guessing.
- **No Scope Creep:** Implement only the active phase in `PLAN.md`. Place extra ideas in a `## Backlog` section.
- **Clean Structure:** Keep functions small and single-purpose; use early returns; delete dead or commented-out code.
- **Comments Explain Why:** Rely on clear naming for readability; use comments only to explain non-obvious tradeoffs or edge cases.
- **Root-Cause Fixes:** Reproduce bugs with a test before fixing; never suppress type errors or linter warnings to force a passing build.
- **Git Hygiene:** Never push commits directly to `main`. Always work on feature branches (`feat/`, `fix/`) with atomic commits, and only merge a Pull Request after all tests pass and review checks are complete.
