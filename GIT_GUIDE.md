# Git & GitHub Guide for ShadowCast

A practical, beginner-friendly, DevOps-ready guide to managing the **ShadowCast** repository professionally — from core concepts and daily commands to conflict resolution, undoing mistakes, GitHub workflows, and ShadowCast-specific version-control habits.

> **Repository Snapshot (verified locally)**
> - **Remote (`origin`):** `https://github.com/Neha874-ctrl/ShadowCast.git`
> - **Current & only active branch:** `main` (tracks `origin/main`)
> - **Default branch check:** `refs/remotes/origin/HEAD` is not set in the local clone; verify GitHub's configured default branch anytime with `git ls-remote --symref origin HEAD`
> - **Tags:** None created yet (good opportunity to cut `v1.0.0` — see [Chapter 9](#chapter-9-advanced-git))
> - **CI Workflows (run on every `push` and `pull_request`):** `.github/workflows/lint.yml`, `test.yml`, `test-e2e.yml`

---

## Table of Contents

1. [Git Fundamentals](#chapter-1-git-fundamentals)
2. [Setting Up ShadowCast](#chapter-2-setting-up-shadowcast)
3. [Daily Git Workflow](#chapter-3-daily-git-workflow)
4. [Branch Management](#chapter-4-branch-management)
5. [Professional Commit Practices](#chapter-5-professional-commit-practices)
6. [GitHub Workflow](#chapter-6-github-workflow)
7. [Conflict Resolution](#chapter-7-conflict-resolution)
8. [Undoing Mistakes](#chapter-8-undoing-mistakes)
9. [Advanced Git](#chapter-9-advanced-git)
10. [ShadowCast-Specific Git Practices](#chapter-10-shadowcast-specific-git-practices)
11. [Complete Practical Workflow (End-to-End Example)](#chapter-11-complete-practical-workflow)
12. [Troubleshooting Common Git Errors](#chapter-12-troubleshooting)
13. [Git Command Cheat Sheet](#git-command-cheat-sheet)
14. [Beginner Exercises](#beginner-exercises)
15. [DevOps Interview Questions](#devops-interview-questions)

---

## Chapter 1: Git Fundamentals

### What is Git?
**Git** is a distributed version control system (DVCS). It takes snapshots of your project files over time so you can track every change, test ideas safely on separate branches, collaborate without overwriting each other's work, and roll back when something breaks.

### Git vs. GitHub

| Tool | What it is | Where it runs | Examples in ShadowCast |
| :--- | :--- | :--- | :--- |
| **Git** | The version control tool itself | Your local machine | `git commit`, `git branch`, `git diff`, `.git/` folder |
| **GitHub** | A cloud hosting & collaboration platform built around Git | Cloud (`github.com`) | Pull Requests, Issues, Releases, GitHub Actions CI (`lint.yml`, `test.yml`, `test-e2e.yml`) |

### Core Terms
- **Repository (repo):** Your project folder plus the hidden `.git/` directory containing all history.
- **Commit:** A permanent snapshot of staged changes with a unique SHA hash (e.g., `b5d0209`), author, timestamp, and message.
- **Branch:** A lightweight movable pointer to a commit. Creating a branch lets you work on a feature without touching `main`.
- **Remote:** A named link to a copy of the repo hosted elsewhere (by convention, `origin` points to `https://github.com/Neha874-ctrl/ShadowCast.git`).
- **HEAD:** A pointer indicating what you currently have checked out (usually the tip of your active branch).

### The Three Areas of Git

```text
  Working Directory          Staging Area (Index)         Local Repository (.git/)
  (files you edit)     ──►   (changes picked for   ──►    (permanent commit
   e.g. README.md             next commit)                 snapshots)
                      git add                     git commit
```

1. **Working Directory:** Normal files on disk (`cmd/main.go`, `backend/app/main.py`, `scripts/shadowcast-app.sh`).
2. **Staging Area (Index):** A "draft box" where you deliberately choose which changes belong in the next commit.
3. **Local Repository:** Permanent history inside `.git/`. When you run `git push`, commits travel from your local repo to GitHub (`origin`).

### How Git Works Internally (Beginner Level)
Git does **not** store line-by-line diffs like older tools — it stores **content-addressed snapshots** inside `.git/objects/`:
- **Blob:** The contents of a file (no filename).
- **Tree:** A directory listing mapping filenames to blobs and sub-trees.
- **Commit:** Points to a root tree, its parent commit(s), author info, and commit message.
- Each object's ID is a SHA-1 hash of its content. Change a single byte and the hash changes — that is why Git detects corruption automatically and makes history tampering obvious.

---

## Chapter 2: Setting Up ShadowCast

### Cloning the Repository
```bash
git clone https://github.com/Neha874-ctrl/ShadowCast.git
cd ShadowCast
```
*(If you prefer SSH after adding your SSH key to GitHub: `git clone git@github.com:Neha874-ctrl/ShadowCast.git`.)*

### Checking Remotes
```bash
git remote -v
```
Expected output:
```text
origin	https://github.com/Neha874-ctrl/ShadowCast.git (fetch)
origin	https://github.com/Neha874-ctrl/ShadowCast.git (push)
```

### Configuring Your Git Identity
Set your name and email once globally (or omit `--global` to set them only for ShadowCast):
```bash
git config --global user.name "Your Name"
git config --global user.email "you@example.com"

# Useful quality-of-life defaults
git config --global init.defaultBranch main
git config --global pull.ff only

# Verify active settings
git config --list --show-origin | grep -E "user\.|init\.|pull\."
```

### Understanding the Local Repository & Checking Branch Status
```bash
# List local and remote-tracking branches with upstream info
git branch -vv -a

# Verify what branch GitHub treats as the default branch
git ls-remote --symref origin HEAD

# Check working tree status
git status
```
Expected `git branch -vv -a` output on this repository:
```text
* main                b5d0209 [origin/main] added the envoy port-forwardhealth detection
  remotes/origin/main b5d0209 added the envoy port-forwardhealth detection
```
Notice the `*` marks the currently checked-out branch (`main`), and `[origin/main]` shows it tracks the remote branch of the same name.

---

## Chapter 3: Daily Git Workflow

### `git status` — Check what changed
Always run this first so you never commit unintended files.
```bash
git status
# Compact form:
git status -s
```
Example output:
```text
 M README.md
?? docs/notes.md
```
- `M` = modified tracked file
- `??` = untracked file (Git is not watching it yet)

### `git diff` — Inspect exact changes line by line
```bash
# Unstaged changes (Working Directory vs. Staging Area)
git diff cmd/api/main.go

# Staged changes (Staging Area vs. last commit)
git diff --staged

# Summary of changed files and line counts
git diff --stat
```

### `git add` — Stage specific changes
Prefer staging explicit files over `git add .` so stray files (like temp logs or `8443`) never sneak in.
```bash
# Stage specific files
git add backend/app/telemetry.py charts/shadowcast/dashboards/grafana-dashboard.json

# Interactive chunk-by-chunk staging (great for separating unrelated edits!)
git add -p scripts/shadowcast-app.sh
```

### `git commit` — Save a snapshot locally
```bash
git commit -m "fix(grafana): align Envoy cluster labels with order-service and diferencia-service"
```
This saves the snapshot **locally** — it has not been uploaded to GitHub yet.

### `git fetch` — Check remote updates safely (no merge)
```bash
git fetch origin
git log --oneline HEAD..origin/main
```
`fetch` downloads new commits into `origin/main` without changing your files.

### `git pull` — Download and integrate remote updates
```bash
git pull origin main
```
With `pull.ff only`, Git refuses messy accidental merge commits when your branch has diverged.

### `git push` — Upload commits to GitHub
```bash
# Push current tracked branch
git push

# First push of a brand-new feature branch (sets upstream tracking)
git push -u origin feat/envoy-metrics-timeout
```

### `git log` — Inspect history
```bash
# Compact visual history
git log -n 10 --oneline --graph --decorate

# Show which files changed in the latest commit
git show --stat HEAD

# History of a single file
git log --oneline -- scripts/shadowcast-app.sh
```

### `git restore` — Discard local edits or unstage safely
```bash
# Unstage a file (keeps your edits in the working directory!)
git restore --staged backend/app/main.py

# ⚠️ Discard unstaged edits in a file (CANNOT be undone!)
git restore backend/app/main.py
```

---

## Chapter 4: Branch Management

Never do everyday development directly on `main`. Keeping `main` always deployable lets you test risky ideas cleanly and trigger GitHub Actions PR checks before merging.

### Naming Conventions
Use a short `type/short-kebab-description` pattern:
- `feat/circuit-breaker-cooldown` — new feature
- `fix/envoy-cluster-label-mismatch` — bug fix
- `docs/update-readme-setup` — documentation
- `chore/deduplicate-gitignore` — maintenance/cleanup
- `ci/pin-kind-version` — GitHub Actions / CI changes

### Creating & Switching Branches
```bash
# Modern syntax (recommended): create and switch in one step
git switch -c fix/grafana-url-encoding

# Switch back to main
git switch main

# List branches with latest commit
git branch -vv
```

### Keeping a Feature Branch Updated
When `main` moves forward while you work on a feature branch:
```bash
git fetch origin

# Option A: Merge main into your branch (safe for shared branches)
git switch feat/my-feature
git merge origin/main

# Option B: Rebase onto origin/main (cleaner linear history for solo branches)
git switch feat/my-feature
git rebase origin/main
```

### Merging & Deleting Branches Safely
```bash
git switch main
git pull origin main
git merge --no-ff feat/my-feature
git push origin main

# Delete local branch safely (refuses if unmerged!)
git branch -d feat/my-feature

# Delete remote branch on GitHub
git push origin --delete feat/my-feature

# Clean up stale remote-tracking refs
git fetch --prune
```
> **Warning:** `git branch -D <branch>` (capital `-D`) **force-deletes** even unmerged commits. Only use it when you are 100% sure you want to throw that work away.

---

## Chapter 5: Professional Commit Practices

### Conventional Commits Format
```text
<type>(<optional scope>): <short imperative summary>

<optional body explaining WHY the change was made>

<optional footer, e.g. Closes #12>
```

Common types for ShadowCast:
- `feat`: New functionality (`feat(desktop): add Envoy port-forward auto-recovery`)
- `fix`: Bug fix (`fix(api): check resp.Body.Close error in Prometheus query`)
- `docs`: Documentation (`docs(readme): document complete architecture and setup`)
- `refactor`: Code cleanup without behavior change (`refactor(xds): extract cluster builder helper`)
- `test`: Adding or updating tests (`test(desktop): add SSRF 422 redaction unit tests`)
- `chore`: Tooling, `.gitignore`, dependencies (`chore(gitignore): remove duplicate __pycache__ entries`)
- `ci`: GitHub Actions workflows (`ci: verify Go 1.26 toolchain across workflows`)

### Real Good vs. Bad Commit Examples (from ShadowCast History)

| Bad (vague) | Better (specific & searchable) |
| :--- | :--- |
| `updated the frontend` | `fix(desktop): tighten telemetry chart spacing and legend contrast` |
| `added PRD` | `docs: add initial ShadowCast product requirements document` |
| `corrected the lint errors` | `fix(api): handle resp.Body.Close error and extract errorKey constant` |
| `added the envoy port-forwardhealth detection` | `feat(launcher): add Envoy /ready health check and auto-recovery monitor` |

### Atomic Commits
Each commit should do **one logical thing** and leave the repo building and passing tests. For example, if you fix a bug in `backend/app/telemetry.py` **and** update `GIT_GUIDE.md`, make two separate commits so either can be reviewed or reverted independently.

---

## Chapter 6: GitHub Workflow

### Forking & Remotes (`origin` vs. `upstream`)
When contributing to someone else's repository (or practicing open-source workflows):
1. Click **Fork** on GitHub.
2. Clone **your fork** (Git names it `origin`):
   ```bash
   git clone https://github.com/<your-username>/ShadowCast.git
   cd ShadowCast
   ```
3. Add the original repository as `upstream`:
   ```bash
   git remote add upstream https://github.com/Neha874-ctrl/ShadowCast.git
   git remote -v
   ```
4. Sync your fork with `upstream`:
   ```bash
   git fetch upstream
   git switch main
   git merge --ff-only upstream/main
   git push origin main
   ```

### Pull Requests (PRs) & Code Reviews
Every PR to ShadowCast automatically runs:
- **Lint** (`.github/workflows/lint.yml`) — `make lint-config && make lint`
- **Tests** (`.github/workflows/test.yml`) — `go mod tidy && make test`
- **E2E Tests** (`.github/workflows/test-e2e.yml`) — Kind cluster + `make test-e2e`

A strong PR description includes:
- **What changed** and **why**.
- **How it was verified** (exact commands run: `go test`, `pytest`, `helm lint`, etc.).
- **Screenshots** for GTK4 or Grafana changes.
- Linked issue (`Closes #14`).

### Issues, Tags & Releases
- **Issues:** Track bugs and roadmap items (e.g., `"Remove tracked certs/ca.key and add .gitignore rule"` or `"Add standalone Apache-2.0 LICENSE file"`).
- **Tags & Releases:** Mark milestone versions with annotated tags and publish GitHub Releases with changelogs (see [Chapter 9](#chapter-9-advanced-git)).

---

## Chapter 7: Conflict Resolution

### Why Conflicts Happen
A merge conflict occurs when two branches modify the **same lines** of the same file (or one deletes a file the other edits) and Git cannot safely guess which version to keep.

### Identifying Conflicts
When `git merge` or `git rebase` stops:
```text
CONFLICT (content): Merge conflict in charts/shadowcast/values.yaml
Automatic merge failed; fix conflicts and then commit the result.
```
Run `git status` — conflicted files appear under `both modified:`.

Open the file and look for conflict markers:
```yaml
<<<<<<< HEAD
  httpSdUrl: "http://172.18.0.1:8000/api/v1/prometheus/targets"
=======
  httpSdUrl: "http://shadowcast-backend.default.svc.cluster.local:8000/api/v1/prometheus/targets"
>>>>>>> feat/in-cluster-backend
```
- Between `<<<<<<< HEAD` and `=======`: **your current branch**.
- Between `=======` and `>>>>>>> ...`: **the incoming branch**.

### Resolving & Verifying
1. Edit the file to keep the correct content and **delete all three marker lines** (`<<<<<<<`, `=======`, `>>>>>>>`).
2. Validate the file (for ShadowCast: `helm lint charts/shadowcast`, `go build ./...`, `pytest`, or `bash -n`).
3. Stage and complete the merge:
   ```bash
   git add charts/shadowcast/values.yaml
   git commit
   ```
   *(If rebasing, run `git rebase --continue` instead of `git commit`.)*

### Aborting Safely
If a merge or rebase goes sideways and you want everything back to how it was before you started:
```bash
git merge --abort
# or, during a rebase:
git rebase --abort
```

---

## Chapter 8: Undoing Mistakes

Choose the **safest** command for the situation:

| Command | Affects History? | Safe After Push? | What It Does |
| :--- | :---: | :---: | :--- |
| `git restore <file>` | No | Yes | Discards **unstaged** local edits (⚠️ edits lost!) |
| `git restore --staged <file>` | No | Yes | Moves file out of staging area; keeps your edits |
| `git stash` | No | Yes | Temporarily shelves uncommitted changes for later |
| `git revert <sha>` | Adds new commit | **Yes (best!)** | Creates a new commit that undoes an old commit |
| `git commit --amend` | Rewrites last commit | **No** (if pushed) | Updates the last local commit message or contents |
| `git reset --soft HEAD~1` | Moves branch pointer | **No** (if pushed) | Undoes last commit, keeps changes **staged** |
| `git reset --mixed HEAD~1` | Moves branch pointer | **No** (if pushed) | Undoes last commit, keeps changes **unstaged** |
| `git reset --hard HEAD~1` | Moves branch pointer | **No — DANGEROUS** | ⚠️ **Deletes** commit AND all uncommitted edits! |

### ShadowCast Examples
```bash
# Undo a broken commit that is ALREADY on origin/main (SAFE!)
git revert b5d0209
git push origin main

# Fix a typo in your last LOCAL (unpushed) commit message
git commit --amend -m "feat(launcher): add Envoy port-forward health detection"

# Temporarily save edits to switch branches urgently
git stash push -m "wip: grafana threshold tweak"
git switch main
# Later, bring them back:
git switch feat/grafana-thresholds
git stash pop
```

> **Golden Rule:** Never run `git reset --hard` or `git push --force` on `main` or any shared branch. If you ever must force-push your own feature branch after a rebase, use `git push --force-with-lease` (it refuses to overwrite someone else's commits).

---

## Chapter 9: Advanced Git

### Interactive Rebase (`git rebase -i`)
Clean up messy local WIP commits on a **feature branch (before merging/pushing)** into crisp commits:
```bash
git rebase -i HEAD~3
```
Actions:
- `pick` — keep commit as-is
- `reword` — keep changes, edit message
- `squash` — merge into previous commit and combine messages
- `fixup` — merge into previous commit and discard message
- `drop` — delete commit

### Cherry-Picking
Copy one specific commit (for example, a hotfix) from another branch onto your current branch:
```bash
git cherry-pick <commit-sha>
```

### Stashing Tips
```bash
git stash push -u -m "wip: new desktop widget"   # -u includes untracked files
git stash list                                   # view saved stashes
git stash apply stash@{0}                        # apply without deleting
git stash drop stash@{0}                         # delete once verified
```

### Annotated Tags & Releases
ShadowCast currently has no tags. When cutting a release:
```bash
git tag -a v1.0.0 -m "ShadowCast v1.0.0: Go operator, FastAPI control plane, GTK4 Cockpit, Grafana dashboard"
git push origin v1.0.0
```
List tags anytime with `git tag -l -n1`.

### GitHub Actions & Branch Protection
ShadowCast's workflows (`.github/workflows/lint.yml`, `test.yml`, `test-e2e.yml`) run automatically on pushes and PRs. Recommended GitHub **Branch Protection** rules for `main` (**Settings → Branches**):
- Require a Pull Request before merging.
- Require status checks to pass: `Lint`, `Tests`, `E2E Tests`.
- Block force pushes and branch deletions on `main`.
- Enable **Require conversation resolution before merging**.

### `.gitignore` Best Practices
- Put generated files, caches, virtualenvs, and secrets in `.gitignore` **before** committing.
- **Keep `.gitignore` clean** — currently ShadowCast's `.gitignore` has duplicate `__pycache__/` and `*.py[cod]` lines at the bottom that can be deduplicated in a small `chore(gitignore):` PR.
- Remember: `.gitignore` only ignores **untracked** files. If a file is already tracked, stop tracking it with `git rm --cached <file>` (this removes it from Git while keeping it on disk).

---

## Chapter 10: ShadowCast-Specific Git Practices

### What to Commit vs. What to Ignore

| Area | Commit (Track) | Ignore (Exclude) |
| :--- | :--- | :--- |
| **Go Operator & API** | `cmd/`, `api/`, `internal/`, `go.mod`, `go.sum`, `Makefile`, `Dockerfile`, `test/` | `bin/*`, `*.test`, `*.out`, `apiserver`, `shadowcast-controller`, `go.work` |
| **FastAPI Backend** | `backend/app/*.py`, `backend/requirements.txt`, `backend/Dockerfile` | `backend/.venv/`, `backend/data/` (`sessions.json`), `__pycache__/`, `*.py[cod]` |
| **Helm & K8s** | `charts/shadowcast/`, `config/`, `deploy/`, `shadowcast-alerts.yaml` | `*.kubeconfig`, local cluster temp files |
| **Grafana** | `charts/shadowcast/dashboards/grafana-dashboard.json`, `templates/grafana-dashboard.yaml` | Temporary exports containing URLs/tokens |
| **GTK4 Desktop App** | `desktop-gtk/shadowcast_gtk/`, `desktop-gtk/pyproject.toml`, `desktop-gtk/tests/`, `desktop-gtk/README.md`, `*.desktop`, SVG icon | `desktop-gtk/.venv/`, `*.egg-info/`, `.pytest_cache/`, `__pycache__/` |
| **CLI** | `cli/shadowcast_cli/`, `cli/pyproject.toml` | `*.egg-info/`, `~/.config/shadowcast/config.toml` (contains Bearer token!) |
| **Scripts & Docs** | `scripts/*.sh` (keep executable bit!), `README.md`, `GIT_GUIDE.md`, `PRD.md`, `docs/` | `/tmp/shadowcast-*.log`, `~/.local/state/shadowcast/*` |

> **Real ShadowCast Repo Cleanup Opportunities Spotted During Inspection:**
> 1. `certs/` currently tracks `ca.key` and `server.key`. **Never commit private keys** — even dev ones. Rotate any keys you ever reused, add `certs/*.key` and `certs/*.srl` to `.gitignore`, and untrack them with `git rm --cached certs/*.key`.
> 2. An empty stray file named `8443` is currently tracked at the repo root (likely from a typoed command) — remove it in a small cleanup PR with `git rm 8443`.
> 3. `ui/node_modules/` is ignored by `ui/.gitignore`, which is why CI stays clean. Always run `golangci-lint` against `./cmd/... ./api/... ./internal/... ./test/...` locally so it skips `ui/node_modules/`.
> 4. Verify `scripts/*.sh` remain executable in Git:
>    ```bash
>    git ls-files -s scripts/
>    # Expected mode: 100755
>    ```

---

## Chapter 11: Complete Practical Workflow

Here is a realistic end-to-end example: adjusting the default Envoy health monitor interval comment/documentation or tweaking a small feature in ShadowCast.

```bash
# 1. Confirm your current branch and make sure your working tree is clean
git status
git branch -vv

# 2. Update main from GitHub before starting new work
git switch main
git pull origin main

# 3. Create and switch to a descriptive feature branch
git switch -c feat/envoy-monitor-docs

# 4. Make your focused edit (e.g., edit scripts/shadowcast-app.sh or docs/)
#    Verify your edit locally:
bash -n scripts/shadowcast-app.sh

# 5. Review the exact diff line by line
git status -s
git diff

# 6. Stage ONLY the intended file(s)
git add scripts/shadowcast-app.sh

# 7. Double-check what is staged before committing
git diff --staged

# 8. Create a clear Conventional Commit
git commit -m "docs(launcher): clarify SHADOWCAST_ENVOY_MONITOR_INTERVAL behavior"

# 9. Push the new branch to GitHub and set upstream tracking
git push -u origin feat/envoy-monitor-docs

# 10. Open a Pull Request on GitHub (via browser or GitHub CLI `gh pr create`),
#     wait for Lint / Tests / E2E Tests CI checks to pass, review, and merge!

# 11. After merging on GitHub, sync local main and delete the merged branch
git switch main
git pull origin main
git branch -d feat/envoy-monitor-docs
git fetch --prune
```

---

## Chapter 12: Troubleshooting

| Error / Situation | Cause | Safe Fix |
| :--- | :--- | :--- |
| `rejected (non-fast-forward)` on `git push` | `origin/main` has commits you don't have locally | `git fetch origin && git pull --rebase origin main` (or merge), then `git push` |
| `error: Your local changes would be overwritten by checkout` | Uncommitted edits conflict with the target branch | `git stash push -m "wip"` → `git switch <branch>` (or commit first) |
| `fatal: Not a git repository` | Running `git` outside `ShadowCast/` | `cd ~/ShadowCast` |
| `detached HEAD state` | Checked out a raw commit SHA or tag instead of a branch | Inspect, then return with `git switch main` (or save work via `git switch -c rescue-branch`) |
| Accidentally committed a file in `.gitignore` | File was already tracked before adding the rule | `git rm --cached <file>` then commit (keeps file on disk!) |
| Accidentally committed a secret/API token | Secret leaked in commit history | **Rotate the token immediately!** Then remove it from the repo (and rewrite history only with team coordination if public) |
| `Your branch is ahead of 'origin/main' by 1 commit` | You committed locally but forgot to push | `git push` (or if you meant to put it on a branch, `git switch -c feat/my-change` first) |
| Merge conflict in `go.sum` | Both branches updated Go dependencies | Accept either side, run `go mod tidy`, verify `go mod verify && go test ./...`, then `git add go.sum` |
| Wrong commit message (not pushed yet) | Typo in latest commit | `git commit --amend -m "correct message"` |
| Permission denied (publickey) on SSH push | SSH key missing or not added to GitHub | Check `ssh -T git@github.com` or switch to HTTPS remote |

---

## Git Command Cheat Sheet

| Command | Purpose | When to Use It | ShadowCast Example |
| :--- | :--- | :--- | :--- |
| `git status -s` | Short working tree status | Before staging, committing, or switching | `git status -s` |
| `git diff` | Show unstaged line diffs | Reviewing edits before `git add` | `git diff cmd/api/main.go` |
| `git diff --staged` | Show staged line diffs | Final review before `git commit` | `git diff --staged` |
| `git add <file>` | Stage specific file | Selecting atomic commit contents | `git add backend/app/telemetry.py` |
| `git add -p` | Stage hunk by hunk | Splitting mixed edits cleanly | `git add -p scripts/shadowcast-app.sh` |
| `git commit -m "..."` | Commit staged snapshot | Saving a logical unit of work | `git commit -m "fix(api): handle close error"` |
| `git switch -c <name>` | Create & switch branch | Starting any new feature or fix | `git switch -c fix/grafana-vars` |
| `git switch <name>` | Switch existing branch | Returning to `main` or another branch | `git switch main` |
| `git fetch --prune` | Sync remote info safely | Checking updates without modifying files | `git fetch --prune` |
| `git pull` | Fetch + integrate changes | Updating `main` after a PR merges | `git pull origin main` |
| `git push -u origin <b>` | Push & link new branch | Uploading a feature branch the first time | `git push -u origin fix/grafana-vars` |
| `git log --oneline -n 10` | Compact commit history | Auditing recent changes | `git log --oneline --graph -n 10` |
| `git show --stat <sha>` | Inspect a commit | Checking what a commit modified | `git show --stat HEAD` |
| `git restore --staged <f>` | Unstage a file | Removing a file accidentally staged | `git restore --staged .env` |
| `git restore <f>` | Discard unstaged edits ⚠️ | Throwing away unwanted local changes | `git restore backend/app/main.py` |
| `git stash push -m "..."` | Shelve dirty work | Temporarily switching branches | `git stash push -m "wip: ui"` |
| `git stash pop` | Restore latest stash | Resuming shelved work | `git stash pop` |
| `git revert <sha>` | Safe undo commit | Reverting a broken commit on `main` | `git revert HEAD` |
| `git merge --no-ff <b>` | Merge branch preserving history | Integrating a completed branch | `git merge --no-ff fix/grafana-vars` |
| `git merge --abort` | Cancel active merge | Backing out of a confusing conflict | `git merge --abort` |
| `git branch -d <b>` | Safely delete merged branch | Cleaning up after PR merge | `git branch -d fix/grafana-vars` |
| `git cherry-pick <sha>` | Copy one commit | Backporting a single fix | `git cherry-pick 0cd92be` |
| `git tag -a <v> -m "..."` | Create release tag | Marking a milestone version | `git tag -a v1.0.0 -m "Release v1.0.0"` |
| `git rm --cached <f>` | Untrack without deleting | Stopping tracking of a generated/secret file | `git rm --cached 8443` |

---

## Beginner Exercises

Practice on a **disposable test branch** so `main` stays untouched:

1. **Feature branch & atomic commits:** Create `docs/git-practice`, add one line to a scratch file, stage with `git add`, inspect with `git diff --staged`, and commit using a Conventional Commit message.
2. **Unstaging without losing work:** Modify a line, run `git add`, then run `git restore --staged <file>`. Confirm your edit is still on disk via `git diff`.
3. **Safe conflict practice:** Create two tiny branches from your practice branch that edit the same line differently, merge the first, then merge the second, resolve the conflict manually, verify no markers remain (`grep -rn "<<<<<<"`), and commit.
4. **Undo with `revert`:** Revert the practice commit using `git revert HEAD` and inspect `git log -n 5 --oneline` to see how history stays intact.
5. **Cleanup:** Switch back to `main` and remove your disposable practice branch (`git branch -D docs/git-practice`).
6. **Real ShadowCast cleanup PR (optional):** Open a clean branch `chore/repo-hygiene` to deduplicate the repeated `__pycache__/` lines in `.gitignore` and remove the stray empty file `8443`.

---

## DevOps Interview Questions

1. **What is the difference between `git fetch` and `git pull`?**
   `git fetch` downloads remote commits into remote-tracking branches (`origin/main`) without touching your working tree. `git pull` runs `git fetch` followed by `git merge` (or `git rebase`).
2. **When should you use `git revert` instead of `git reset --hard`?**
   Always use `git revert` on shared/pushed branches like `main` because it appends a new compensating commit without rewriting history. `git reset --hard` rewrites history and permanently destroys uncommitted work.
3. **How do you prevent accidental commits of secrets (like API tokens or kubeconfigs)?**
   Keep secret paths in `.gitignore`, store runtime tokens outside the repo (like ShadowCast's `~/.config/shadowcast/config.toml` with mode `0600`), stage explicit files instead of `git add .`, inspect `git diff --staged`, and enable secret scanning / pre-commit hooks.
4. **If a secret is accidentally pushed to GitHub, is deleting it in a new commit enough?**
   No. The secret still exists in Git history and any clones. **Rotate/revoke the credential immediately** first, then decide whether to purge it from history.
5. **Why is `git merge` sometimes preferred over `git rebase`, and vice versa?**
   `rebase` gives a clean, linear history on private feature branches before review. `merge` preserves exact integration history and is safe for shared branches where rewriting commits would break teammates' clones.
6. **What does `git push --force-with-lease` protect you from?**
   Unlike `--force`, it refuses to overwrite the remote branch if someone else pushed new commits since your last fetch.
7. **How does GitHub Actions fit into a branch-based workflow?**
   In ShadowCast, every Pull Request automatically runs `Lint`, `Tests`, and `E2E Tests`. Combining PRs with branch protection prevents broken code from landing on `main`.
8. **How do you stop tracking a file already in Git without deleting it locally?**
   `git rm --cached <file>`, add the pattern to `.gitignore`, and commit.
