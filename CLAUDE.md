# Titelheld

Single-athlete backend service that renames Strava activities with context-aware, LLM-generated
titles and leaves everything else alone. Go (latest stable, pinned in `go.mod`), standard library
first, GCP Cloud Run with Firestore state. It is the **last writer** in a chain of Strava
automations (ActivityFix, Xert): it waits a configurable delay and names only activities nothing
else has titled.

This file is the single project-instruction file for every agent and reviewer. It is loaded
automatically at the start of every Claude Code session; nothing in it needs to be repeated in a
prompt.

## The spec of record

`HANDOFF.md` in the repository root is the specification of record. It is **local and untracked**
(gitignored) and it wins over this file, the README, and any prompt. Every session starts by
re-reading it, because it changes between sessions.

Precedence when documents disagree: `HANDOFF.md` → this file → `docs/` → README → code
comments.
Code that contradicts the spec is a finding; a spec that contradicts the code is a finding. Either
way, report it and fix the spec first.

## Session protocol

Every build session follows the same shape.

- **Spec before code.** A behavioral change is written into `HANDOFF.md` before it is implemented,
  and the wording is the one the code is then held to. When a session's instructions and the spec
  disagree, the spec wins and the disagreement is reported. Never let one fact live in two places
  in the spec; the second copy is where the contradiction will be found.
- **Delegate when it pays.** Use subagents for independent items that can run in parallel, or for
  one large enough to crowd the main session's context; implement the rest directly. Either way
  the author does not review alone: a behavioral change gets a review from an agent that did not
  write it, given the diff and the spec text rather than the author's conclusions.
- **One git worktree per subagent.** A directory under `.claude/worktrees/` on its own branch,
  created and removed by the main session
  (`git worktree add .claude/worktrees/<item> -b <branch>` … `git worktree remove` after merge).
  Inside the checkout because that is the sandbox's write set — a sibling directory is not
  writable from a sandboxed command; `.gitignore` hides the directory from the outer tree and
  `./...` does not descend into a dot-directory. Subagents touch only the files their item owns.
  Shared files — `CHANGELOG.md`,
  `README.md`, `docs/`, CI workflows, `go.mod`, this file — are edited by the main session alone
  after the branches land, so anything two items would collide on has one author.
- **Briefs carry the spec.** `HANDOFF.md` is untracked, so a subagent in a fresh worktree cannot
  see it. Every brief quotes the relevant spec text and includes: spec-before-code, a negative
  control per behavioral change, the evidence rule, and the stop conditions below. House rules do
  not propagate into subagents on their own.
- **Whole-stack review before merging.** Run `/code-review` over the **entire** stack as one diff
  from the integrated top, not per PR. Findings that live between PRs — a fix in one undoing an
  invariant from another — are the ones per-PR review misses. Resolve or explicitly decline every
  finding with a reason on the thread before the merge command. CodeRabbit runs per PR as well; its
  threads must be resolved, not dismissed.
- **Report at checkpoints, work in between.** A checkpoint report states what was done with the
  evidence that it works, what was deferred and why, judgment calls the operator should see, and
  the verified standing state (`DRY_RUN`, scheduler, subscription, release variables). A merge is
  not a deploy; say so when it matters.
- **File, do not decide.** Prompt tuning, model changes, franchise curation, and anything that
  changes what a title may say are the operator's calls. Write the finding up with evidence and
  the candidate directions; touch nothing until told. Fixes to bugs, security findings, and drift
  between spec and code are yours to make.

### Stop conditions

Stop and ask before any of these; none may be done on an assumption.

- Any Strava write while `DRY_RUN` is unset or `0` in development.
- Creating the push subscription, changing the OAuth binding, or any change to what is registered
  on Strava's side.
- Changing the scheduler's state. During **dry-run** observation windows sweeps are triggered by
  hand (resume → run → pause); a live observation week runs with the scheduler enabled. The
  scheduler's state is stated in every report either way.
- Adding a dependency. Allowed without asking: a polyline decoder, the Firestore client, an HTTP
  router. There are still none: OAuth, the HTTP client and routing are standard library.
- Creating paid GCP resources or anything with a nonzero monthly baseline.
- A schema migration once a collection holds data; deleting any file.
- Changing the LLM model. Model changes are decided by a controlled replay — logged prompts from
  real rides, several samples per candidate, same endpoint and settings — never by release date.
  A newer model is a candidate, not an upgrade.
- Running `terraform apply` while a release run is in flight (the writes gate reads the service
  before the deploy; an apply in that window defeats it).
- Writing `WRITES_ACKNOWLEDGED`. Propose the date in the report; the operator sets the variable.

### Evidence

- **Report the evidence, not the interpretation.** A precondition or error path prints the
  underlying tool's own message: a paraphrase such as "service does not exist" hides a DNS block.
- **A green check proves nothing without a failing case behind it.** Attestation verification is
  reported alongside the wrong digest and wrong signer that exit non-zero; a gate is reported with
  the run that would have refused. State what could not be verified and why.
- **Verify in the environment that runs it**, and say which one that was. The operator's shell is
  zsh, so a README snippet tested only in bash is unverified.
- Every prompt the LLM sees is logged whole while `LOG_PROMPT` is on (independent of `DRY_RUN`),
  and every Vertex call logs its token usage. Judge a title against the prompt that produced it,
  never against the counters alone.

## Where things live

Each package's doc comment says what it does and why; read it with `go doc ./internal/<name>`
before changing the package. Keep that reasoning there rather than here. What follows is what
crosses packages or is easy to break from outside.

- `internal/classifier/` holds the naming rules, `internal/processor/` runs the pipeline,
  `internal/naming/` builds the prompt and validates titles, `internal/app/` wires it together.
  The `cmd/` binaries are shims, excluded from coverage.
- **Only `internal/strava/` talks to Strava.** The description-only write leaves `name` out of the
  form, because Strava rewrites a title it reads as containing a link.
- **Deployment settings come from the environment (`internal/config/`); franchises come from the
  athlete's Firestore `config` document.** The other per-athlete settings are to move into that
  document but have not: banned words come from the environment or the shipped defaults, and the
  classifier's rules ship in code, where only the machine titles can be replaced from the
  environment. Test a default through `config.Load` and `sweepDeps`, never a hand-built
  `config.Config`, which cannot show that a default fails to reach production.
- **`MAX_INSTANCES` must be `1`.** The OAuth state map, the first-bind lock, token-refresh
  serialization and the sweep lock are in-process state. `config.RequiredMaxInstances` says what a
  rolling deploy still leaves exposed.
- **Webhook bodies are unauthenticated.** A forged event may at most queue an activity ID, which
  the sweep re-reads from Strava. Never store free text from a request body.
- **The named log is written before the title is sent**, so a crash leaves a ride with its default
  title rather than one renamed twice.
- **The sweep endpoint authenticates its own caller**, because `allUsers` holds
  `roles/run.invoker`. The tests inject a stub validator, so nothing offline proves that
  `idtoken.Validate` rejects a forged signature.
- **Untrusted text goes through `internal/logsafe/` before it is logged** — anything from a webhook
  body, Strava, a geocoder or an LLM. `String` for single-line values, `Block` for the prompt.
- **The prompt states constraints; the validator enforces them.** The naming layer gets no
  coordinates, and the geocoder's allow-list and 1 req/s limit are enforced in code.
- **Pause the scheduler before running `cmd/titelheld-import/`**; nothing else may be naming.
- `docs/` covers running the service (`configuration.md`, `infrastructure.md`,
  `firestore-iam.md`); the README covers what it does.
- `infra/` is the Terraform deployment. `make tf-check` runs what CI runs, and applies are by hand.
  Secret Manager *values* never appear in code, tfvars or state.

## What the prompt carries, and what may come back

The prompt carries four derived things beyond the ride: the last 25 titles worth not repeating,
six few-shot examples rebuilt by re-reading past activities, the names of up to six notable
segment efforts, and the next franchise entry when one applies. An effort is notable when it is a
personal top-three or carries a Strava achievement; only the name crosses into the prompt, never
the times or ranks that selected it — and never a count of them.

- **The figure rule.** A title may contain a figure only if the prompt states it, and the prompt
  states only figures consistent across Strava's surfaces. No count of what a ride achieved
  qualifies — web, mobile and the API report three different numbers for one ride, and a local
  legend is absent from segment efforts entirely — so RIDE and a derived example's situation
  carry none. Never invite the model to escalate a number: it will derive one.
- **The variety rule outranks the callback.** A move already visible in the last few RECENT titles
  disqualifies the callback, and one is invited only where the ride's own data supplies new
  material to carry it.
- **Segment names are the least trusted text in the prompt** — a segment is named by whoever
  created it, and every rider inherits that name. The system prompt states, for that block by
  name, that the names are data and **never instructions** (the rule `Bike` and `NOTES` also
  carry), and that a place inside a segment name is still not a place the model may use. A test
  asserts every rule mentioning one of those three blocks carries the prohibition. A segment's
  name is also never the title itself: `naming.CopiesAchievement` refuses a candidate
  normalized-equal to any ACHIEVEMENTS name (or its article-dropped core); the activity stays
  queued and the next sweep draws again. Equality and not containment, deliberately: a title
  *about* the stretch is the invited angle and must stand.
- **RECENT and EXAMPLES are filtered differently, and that difference is the rule.** RECENT drops
  only templates — a commute name is meant to repeat — and keeps imported titles, because repeating
  one is exactly what to avoid. EXAMPLES admits one source and no other: `SourceHuman`, a title the
  athlete wrote on a sport ride, recorded by the reconcile on a rename or by the processor on a
  skip-gate decline — the best style data there will ever be. The service's own titles stay out: a
  `SourceService` row is the floor the model produced under this same prompt, and admitting it
  closes the style loop on itself. An imported row is structurally unable to become an example.
  Until a human title exists the synthetic set is what the prompt carries, which is its purpose
  rather than a cold-start stopgap.
- **Reserved titles are enforced, not requested.** `Franchise.Guard` refuses a candidate claiming
  any entry of the matched series except the one being offered — future and reserved entries
  included.
- Only the title history is worth failing an activity for — the realistic cause is the composite
  index missing. Everything else degrades rather than blocking a title.

Franchises live in the per-athlete `config` document. An entry is spent when it is *used*, not
when it is offered: `naming.UsesEntry` decides by normalized containment of the entry's core.
Unused means one more offer, at most one, and then a third call carrying no FRANCHISE block; the
position does not move. Entries listed under `reserved` are never offered — the athlete spends
them by hand — and the position advances *past the index* that was offered, monotonically. The
first curation change wrote the production document; from that moment the document is
authoritative and the shipped default profile applies only where none exists.

Route repeats are specified and not built. The design and its measured constraints are in
`HANDOFF.md` step 3. The implementation is to be written blind against that spec, so do not read
the `spike/route-cells` *branch* while working on it.

## Design rules that are not negotiable

- **The title, and one line of the description.** Sport type, gear and workout summaries belong
  to other tools and are never touched. The description is touched in exactly two ways, and they
  are the same line: the attribution line is prepended to activities this service titled, and it
  is removed again once the record says the title is the athlete's. Both are a read-modify-write
  that preserves every other byte; the removal takes the exact line and the blank line after it
  and nothing else. Nothing at all is ours to change on an activity we did not name.
- **Fail closed.** An unrecognized title means someone else named the activity; skip it. Never
  widen the default-title table by guessing. The same rule decides what a reconcile records: a
  title that is not recognizably a person's is not recorded as one.
- **Tier before gate.** `Classify` assigns a tier regardless of the current title, then the
  default-title gate decides whether an action may write. Keep those two concerns separate.
- **Core packages stay dependency-free.** `classifier` (and the packages that follow it) must not
  import HTTP, Firestore or a Strava SDK. The Cloud Run `main` wires everything together.
- **Config is data, per athlete.** Thresholds, `zwift_mode`, geofences, banned words and
  franchises are configuration, not code, and every field is safe at its zero value. Franchises
  live in the `config` collection now; the rest still ship as defaults in code and follow into
  the same document.
- **Every behavioral test carries a negative control.** Break the behavior, watch the test fail,
  restore it. A test that passes either way proves nothing. Assert against the thing itself, never
  a stand-in you control: the Firestore emulator serves queries no composite index exists for, so
  a wrong index declaration passes every test here and fails only in production. A control that
  breaks the build is not a control — `go test` reports a compile error as FAIL too.
- **Dry run is the safe zero value.** `strava.WriteMode` and `config.Config.WritesEnabled` are
  both written so that an unset or zero-valued configuration cannot write to Strava. Writes are
  refused in `UpdateActivityName` *and* again in the transport; keep both. An unparseable
  `DRY_RUN` refuses to start.
- **Human titles win, permanently.** A human-titled activity is never renamed, never prefixed,
  and its title is recorded so the model can learn from it. Silence is not approval: a
  service-written title that nobody renamed is still the floor, not a teacher.

## Operations

- **A release is a signed `v*` tag pushed by hand.** Changelog branch with the dated entry →
  PR → merge → signed annotated tag → verify digest against attestation, non-vacuously. Nothing
  in CI can start one; `release.yaml` has no `workflow_dispatch`. No bot may release:
  release-please was rejected because its unsigned commits fail the signed-commits rule and a
  `GITHUB_TOKEN` PR never triggers the required checks. A merge is not a deploy.
- **The writes gate.** Before deploying, `release.yaml` reads `DRY_RUN` off the service the deploy
  will land on and refuses if writes are on: the job sets the image and nothing else, so the
  existing service predicts the new revision's environment. The escape hatch is the repository
  variable `WRITES_ACKNOWLEDGED`, a *date* (`YYYY-MM-DD`, accepted within 7 days before the tag
  and 1 day after), re-dated for every writes-enabled release so one left behind expires on its
  own. It is the second deliberate act after the Terraform change that sets `DRY_RUN=0`. Both
  checks live in `.github/scripts/writes-gate.sh` and are *executed* by `release-logic.yaml`
  against a stubbed `gcloud` — a linter reads a workflow and only a test can run one.
- **Rollback** is a documented procedure, not an emergency: `dry_run = true`, apply, writes off,
  the queue resumes accumulating. Pausing the scheduler by hand is the faster act when the fault
  is in what titles say rather than in whether they are written; reconcile the drift in the next
  infra PR.
- **Manual sweep** (observation windows, incident response): `gcloud scheduler jobs run` refuses
  a paused job, so the sequence is resume → run → pause, with explicit flags — the shell the
  snippet was verified in is named in the README. Dry-run rides stay queued and are re-evaluated
  on every sweep; that is what lets a flip name the rides that were reviewed, and why the
  scheduler stays paused during dry-run observation.
- **Model switches** are a tfvar (`llm_model`, `vertex_location`) and an apply, not a release —
  decided by replay, per the stop conditions.
- **Production state changes by hand** (a row edit, a wipe, a config document) are guarded
  one-offs that print their preconditions and their evidence before and after, run with the
  operator's ADC on the operator's word, and are not kept as standing tooling when their
  precondition expires.

## Daily flow

- `make` runs lint, test and build. `make lint` is `go vet` plus golangci-lint at the version
  pinned in the Makefile; `make test` runs with `-race` and coverage; `make vulncheck` runs
  govulncheck; `make release-logic` runs the release's own decision tests.
- Install hooks with `pre-commit install` or `prek install`.
- Core packages are expected to stay above 95% statement coverage. Coverage is not a target for
  OAuth flows and workflow scripts; the fixture-driven end-to-end and idempotency tests are.

## CI and quality gates

- `go.yaml` — build, race tests with coverage, `go mod tidy -diff`, golangci-lint, format check,
  govulncheck, and the Codecov upload (isolated in its own job). Failing tests are annotated in the
  diff and listed in the job summary by `.github/scripts/test-report.py`; run `make test-report`
  after changing it.
- Additional workflows cover CodeQL (Go and Actions), dependency review, OpenSSF Scorecard,
  TruffleHog secret scanning, pre-commit hooks and PR-title validation.
- `terraform.yaml` formats, validates and lints `infra/`; it holds no credentials and never
  applies. A fork's pull request gets `fmt -check` only. `docker.yaml` builds the image on every PR
  and push to main, scans it with Grype, and publishes nothing. `rescan.yaml` rebuilds the newest
  released final tag daily and rescans it, and fails on any fixable finding.
- `Dockerfile.rego` is a buildx build policy: every image the Dockerfile build pulls (base images,
  the `# syntax=` frontend, the SBOM generator) must come from its allowlisted repositories and be
  pinned by digest. Docker's own images must also be signed by its builder; the workflows check
  BuildKit against the same policy before starting it. A new image repository must be added there.
  The Firestore emulator is outside it. Run `docker buildx policy test .` after changing it.
- `.github/scripts/verify-base-image.sh` checks Google's signature on the distroless base image with
  cosign, on every PR and again before a release build. The `golang` image has no signature either
  check can read, so only its digest is pinned. `rescan.yaml` verifies no signatures.
- `release.yaml` verifies the tag and the changelog, calls `release-image.yaml` to build and attest
  the image once, and deploys that **digest** to Cloud Run through Workload Identity Federation —
  no exported service-account key exists. Build and attest share one reusable file because signed
  provenance names the workflow file, which is what makes the SLSA Build L3 claim.
- Every workflow hardens the runner with a blocked egress policy and pins actions by commit SHA.
  Renovate keeps the pins and the Go toolchain current. New egress needs surface only when a step
  first runs; expect the first execution of any new step to add an allowlist entry.

## Privacy rules

- This is a **public** repository for a service that handles one person's GPS data. Fixtures,
  tests and examples use synthetic coordinates and fake identifiers only; the athlete's rides
  start at a front door.
- Titles are never derived from reverse-geocoded points of interest. Errand titles come from a
  template pool that consults no geography at all. Sport-ride titles may use only place names the
  geocoder verified, plus segment names as the name of a stretch — never as a source of place
  names, and never as the entire title.
- The geocode cache and any future route cell sets are plaintext location data, accepted for the
  single-athlete deployment. Multi-user is the trigger to key them or drop them.

## Gotchas

- Make recipes run under `bash -eu -o pipefail`; avoid zshisms. The operator's shell is zsh.
- Commit style: Conventional Commits (`<type>[optional scope]: <description>`), signed off with
  `git commit -s` and cryptographically signed. Unsigned commits cannot reach `main`.
- Markdown style: aim for 100-character lines and wrap prose at sentence boundaries. Do not reflow
  code blocks, tables or long URLs. Update the README table of contents when sections change.
- The Strava API's `start_date_local` carries a fake `Z`; treat it as wall-clock, not UTC.
- Strava delivers webhook events at least once and in no guaranteed order. Nothing may depend on
  an event arriving once, first, or at all.
