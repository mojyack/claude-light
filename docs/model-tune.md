# Model tuning: which tweaks to turn on

Tweaks (`--tweaks` / `$CLAUDE_LIGHT_TWEAKS`, see the README) are off by
default. This file records which ones help which model, and the evidence.
Measurements are from 2026-12; models change, so measure again before
relying on an old result.

## Recommendations

| Model (default effort) | `enable-edit-tool` | `forbid-big-search` |
|---|---|---|
| `claude-opus-5-5-high` | off: no effect (the tool goes unused) | no data |
| `gpt-6.1-sol-medium` (Codex) | **on** | no data |
| `gemini-4-hydrogen-medium` (agy) | either (used, costs a little more) | no data |
| `auto/auto-high` (Muse) | either (used, costs the same) | no data |

`forbid-big-search` is a guard against a rare accident (a search of the
whole disk running until the timeout); it has not been measured per model.

## enable-edit-tool

Without it the model edits files through bash: mostly a Python script of
`str.replace` calls, sometimes `sed -i` or a heredoc. With it the model
also gets an edit tool in the format its provider's models were trained
on:

- Claude: Anthropic's text editor tool (`text_editor_20250728`)
- Codex: `apply_patch`, the freeform tool of the Codex CLI
- Antigravity: the Gemini CLI's `replace` and `write_file`
- Muse: an `edit` command (SEARCH/REPLACE blocks) described in the tool
  protocol

Every one changes a file only if the old text is found exactly (a patch's
lines, as Codex matches them), and otherwise changes nothing and says
where something close is. Edits are shown to the user as a diff.

### Experiment

Four one-shot tasks, each run in a fresh git repository and checked by a
script the model did not see:

1. three changes to a 1400-line file (the stdlib `configparser.py`)
2. a fix to one of six C functions that share identical lines, leaving
   the others byte for byte the same
3. a shell script full of quotes, tabs and `<<'EOF'` here-documents
4. a rename across five files, tests and README

Two runs per task and setting for Claude and Codex, one for Muse; agy's
quota ran out, leaving it one run per task with the tweak and one of tasks
3 and 4 without. Means per run:

| Model, setting | Passed | Edits made with the tool | Output tokens | Round trips | Seconds |
|---|---|---|---|---|---|
| Claude, off | 8/8 | - | 2483 | 5.1 | 23 |
| Claude, on | 8/8 | 0 of 11 | 3034 | 6.9 | 56 |
| Codex, off | 8/8 | - | 869 | 4.1 | 26 |
| Codex, on | 8/8 | 9 of 9 | 1080 | 5.4 | 32 |
| agy, off | 6/6 | - | 5998 | 9.2 | 47 |
| agy, on | 4/4 | 15 of 16 | 5216 | 9.8 | 49 |
| Muse, off | 4/4 | - | 2365 | 6.0 | 30 |
| Muse, on | 4/4 | 4 of 5 | 2375 | 6.5 | 29 |

(Claude's "on" mean includes one run that fetched and ran CPython's own
configparser tests, 300 s; without it the time is like "off".)

- Every run passed and no edit went wrong, with or without the tool:
  these tasks did not tell the settings apart on results.
- Claude did not use the tool for a single edit and wrote Python scripts
  instead, 96% of them checking that each old text was found (assert).
  The tweak changes nothing for it.
- Codex used `apply_patch` for every edit without being told to. Without
  it, only 38% of its Python edit scripts checked that the old text was
  found; a `str.replace` that misses changes nothing and says nothing.
  With the tool, a miss is an error. This is the reason to turn it on.
  The cost: about one round trip and a few seconds more per task.
- Given a plain JSON edit tool (`file_path`, `old_string`, `new_string`,
  as in Claude Code) instead of `apply_patch`, Codex used it for 0 of 9
  edits. The trained format is what makes the tool used. (For Claude and
  agy the plain tool did no better than their trained ones: Claude used it
  for 3 of 13 edits, agy for all, at the same cost.)
- Antigravity and Muse used their tools for nearly every edit, for about
  the same cost as editing through bash (Antigravity: a little more when
  measured again, below).
- Muse once wrote `edit report.sh <<'EOF'` for a script that has `EOF`
  lines: the here-document ended early, the edit command refused the cut
  block (changing nothing) and bash ran the rest of the text as commands.
  The tool protocol's example now uses `<<'END_EDIT'`, and the error says
  why.

### Antigravity again, with tool descriptions (2026-12-15)

The runs above gave agy `replace` and `write_file` without their
descriptions (only the names and parameters went out). Measured again
with the same tasks, two runs per task and setting:

| Setting | Passed | Edits made with the tool | Output tokens | Input tokens | Round trips | Seconds |
|---|---|---|---|---|---|---|
| off | 8/8 | - | 4873 | 51706 | 8.0 | 33 |
| on, no descriptions | 8/8 | 30 of 30 | 4448 | 58570 | 9.4 | 39 |
| on, with descriptions | 8/8 | 31 of 31 | 4892 | 64381 | 9.2 | 40 |

- The descriptions change nothing measurable: the model used `replace`
  for every edit either way (never `write_file`, never
  `expected_replacements`).
- Against "off", the tool costs about one round trip, 7 seconds and 25%
  more input tokens per task; output tokens are about the same. No run
  failed and no edit went wrong in either setting.

### Telling the model to use the tool

With "To change part of a file, use your file editing tool rather than sed
-i or a script." appended to the system prompt (`-a`), Claude (with the
text editor or the plain tool) and Codex (with the plain tool) used the
tool for nearly every edit, but spent 20-30% more output tokens and more
round trips (Codex: 7.8 instead of 4.1), nearly all of it on the rename
across files, which one `sed` or Python command does. The results were the
same. Do not add such a prompt.
