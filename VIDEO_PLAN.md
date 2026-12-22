# Video plan

Two videos. Video A is for non-technical viewers. Video B is for engineers.

## Summary (plain language)

AI coding assistants are strong but costly. Much of their work is routine: they
read long logs, look for code across many projects, and write commit notes. This
toolkit gives that routine work to smaller AI models that run on the team's own
computers, at no cost. The expensive assistant then uses its time on the hard
decisions. The toolkit sets itself up for the size of each computer. It shows
what each task cost, so nothing becomes expensive without notice. A team can also
let it fix simple issues without supervision. It cannot start before two
separate approvals by a person, and it never merges its own work.

## Architecture outline

**Parts**

| Part | What it is |
|---|---|
| Frontier agent | Claude Code or Codex. Does planning, hard debugging, implementation. |
| Plugin skills | `/agent-harness:fix-issue`, `review-pr`, `delegate`, `add-repo`, `watch-repo`, `harness-init`. |
| `offload` MCP server | `compress_context`, `workspace_search`, `draft`. Local, free. |
| `delegate` MCP server | Hands one scoped task to a second frontier CLI in its own git worktree. Metered. |
| LiteLLM proxy (`127.0.0.1:4000`) | Serves three aliases: `local-big`, `local-fast`, `local-embed`. Disk cache, 24h. |
| Ollama | Runs the local models. Tier profile picks them from RAM (32 / 64 / 128 GB). |
| Hosted OSS endpoint | Fallback rung for `local-big`. Required on the 32 GB tier. |
| Workspace index | Embeddings of every repo in the workspace (`lib/workspace_index.py`). |
| Usage journal | `var/usage.jsonl`. One row per call: alias, model, tokens, fallback flag, cache hit. |
| `bin/` tools | `setup.sh`, `init`, `sync-workspace`, `local`, `usage-report`, `eval`. |
| Unattended layer | `issue-watch` and `org-watch` + `watch-tick` gate. Off by default. |

**Flows**

1. **Setup.** `setup.sh` reads RAM → picks tier profile → pulls models → starts
   proxy. `bin/init` writes `config/`. `bin/sync-workspace` clones repos.
   `bin/local index` builds the search index.
2. **Offload (the main loop).** Frontier agent → MCP tool → `harness_lib` → LiteLLM
   alias → Ollama (fallback: hosted OSS) → short result back to the agent → one
   row in the usage journal.
3. **Delegation.** Frontier agent → `delegate` → new worktree → Codex or Claude CLI →
   edits on branch `delegate/<task-id>` → summary back → journal row
   `route=frontier` with cost.
4. **Measurement.** `bin/usage-report` reads the journal, Claude transcripts and
   Codex sessions → tokens per rung, fallback count, cache hits.
5. **Unattended (optional).** launchd → `watch-tick` (STOP, trust, budget, slots) →
   repo's own poll script → branch + pull request. Two human keys before first run.
   Workers never merge.

```
           ┌──────────────── frontier agent ────────────────┐
           │                                                │
     offload MCP                                       delegate MCP
 (compress / search / draft)                      (worktree → 2nd CLI)
           │                                                │
      LiteLLM proxy ── cache                         delegate/<id> branch
      │         │
   Ollama   hosted OSS (fallback)
           │                                                │
           └────────────── var/usage.jsonl ─────────────────┘
                                 │
                          bin/usage-report
```

---

## Script A: explainer for non-technical viewers (about 75 s)

No code on screen. Captions show the narration. No voice.

| # | Scene | Time | On screen | Caption (narration) |
|---|---|---|---|---|
| 1 | Title | 0–5 s | "Agent Harness" and a sub-line | "Agent Harness: let expensive AI do expensive work." |
| 2 | Problem | 5–20 s | A large coin stack drains as small task cards (log, search, note) go into a big "AI" box | "AI coding assistants are powerful, but each task costs money. Much of their time goes to routine work: they read long logs, search for code, and write notes." |
| 3 | Idea | 20–30 s | The cards split: routine cards go to a small "local" box, one hard card stays with the big box | "Agent Harness sends that routine work to small AI models on the team's own computers. They cost nothing to run." |
| 4 | Architecture | 30–55 s | Parts appear one at a time, arrows animate: Developer → Main assistant → Harness → Local models; dashed arrow Harness → Cloud backup; Harness → Cost log | "The developer works with the main assistant as usual. When a task is routine, the assistant gives it to the harness. The harness runs it on a local model. If that model is not available, a backup model in the cloud does the work. Every task goes into a cost log." |
| 5 | Safety | 55–63 s | Two keys turn; a gate opens; "never merges" badge | "Teams can let it fix simple issues without supervision. It starts only after two separate approvals, and a person always merges the work." |
| 6 | Result | 63–72 s | Three big stats appear: "Routine work: free", "Every cost visible", "Same setup on any Mac" | "The result: the expensive assistant spends its time on the hard problems, and the team sees what each task cost." |
| 7 | Close | 72–78 s | Title, one-line tagline | "Agent Harness. Use expensive AI only where it is necessary." |

Stats in scene 6 are qualitative on purpose. The repo has no measured savings
figure, so the video does not invent one.

---

## Script B: demo for engineers (about 2.5 min)

Recorded with VHS. Runs in a sandbox: `HARNESS_ROOT` points at a temp copy, and a
small stub OpenAI-compatible server in `demo/` stands in for the LiteLLM proxy.
No Ollama, no keys, no network, and the real `config/` and `var/` are not touched.
Output shown is real output of the real commands against that stub.

| # | Time | Command | What the viewer sees | Caption / note |
|---|---|---|---|---|
| 1 | 0–10 s | `cat demo/intro.txt` | One-line purpose | "Offload low-judgment work to local models. Keep frontier tokens for reasoning." |
| 2 | 10–30 s | `bin/init --answers examples/acme/answers.yaml --no-symlinks` | `config/` generated for the fictional two-repo team | Six wizard answers, four files. |
| 3 | 30–45 s | `bin/local models` | Three aliases and what they resolve to on this tier | Same alias on every tier; model changes. |
| 4 | — | ~~`bin/local health`~~ | Dropped in Phase 2 | It probes the real Ollama on the recording machine, so its output is not reproducible. `models` shows the proxy and aliases. |
| 5 | 70–95 s | `bin/local summarize demo/fixtures/build.log --focus "why it failed"` | 3,000-line log → 5-line brief | This is what `compress_context` gives the agent. |
| 6 | 95–115 s | `bin/local search "order response serialization" --limit 5` | Paths across both fixture repos | Blast radius in one call. |
| 7 | 115–130 s | `git diff --cached \| bin/local draft commit` | A commit message from `local-fast` | Commit messages cost zero frontier tokens. |
| 8 | 130–150 s | `bin/usage-report --days 1 --by-tool` | Calls per tool and alias, tokens, fallback count, cache hits | Every call journaled. Nothing estimated. |
| 9 | 150–165 s | `cat demo/architecture.txt` | The ASCII diagram above | Agent → MCP → proxy → Ollama / hosted; journal → report. |

Open points for Phase 2 (will confirm in a dry run before recording):
- Steps 6–7 need small fixture repos under `demo/fixtures/` and an index built
  against the stub's embeddings. If the stub embedding gives poor ranking, I will
  use fixed vectors so the result is stable.
- `bin/local health` also probes Ollama. If it fails in the sandbox, I will show
  its real failure line, not hide it, or drop the step. I will not change app code.
- Tools missing on this machine: `vhs`, `ttyd`, `ffmpeg`. I will install them with
  Homebrew in Phase 2. Node is present for Remotion.

## Deliverables (later phases)

- `demo/demo.tape`, `demo/demo.gif`, `demo/demo.mp4`, stub server, fixtures, `make demo-video`.
- `video/` Remotion project → `video/out/explainer.mp4` (1920×1080, 30 fps).
- README: GIF under the title, new "Videos" section.
