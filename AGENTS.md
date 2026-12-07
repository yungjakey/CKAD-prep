# CKAD Prep — agent guide

A CKAD practice tool with a testing framework an agent can drive end to end.

## Layout

```
src/ckad/
  checks.py     Check model: assertions over kubectl output, with retry
  cluster.py    Context guard + sandboxed kubeconfigs (blast-radius control)
  session.py    Session state under $CKAD_HOME (default ~/.ckad)
  harness.py    Runner + solvers (noop / solution / script)
  validate.py   Corpus lint + live replay with a negative control
  agent.py      JSON protocol (`ckad agent ...`)
  cli.py        Interactive CLI
  report.py     Terminal rendering
tests/
  unit/         Offline. Fast. No cluster, no network.
  contract/     Parametrized over the whole exercise corpus.
  live/         Marked `live`; needs a cluster. Opt in with `pytest --live`.
```

## Setup

```bash
uv sync
scripts/setup.sh          # kind cluster 'ckad-prep' + metrics-server + ingress-nginx
uv run ckad doctor        # verify prerequisites, cluster, corpus
```

`setup.sh` writes the cluster's credentials to its own kubeconfig,
`~/.kube/ckad-prep.yaml` (`CKAD_KUBECONFIG` overrides), and ckad uses that path
even before setup creates it. Setup refreshes the kind entries in
`~/.kube/config`; cleanup removes them after cluster deletion. Both preserve the
current context. Override the shared path with `CKAD_SHARED_KUBECONFIG` or set it
empty to disable updates. Cluster commands target `kind-${CKAD_CLUSTER_NAME:-ckad-prep}`. Rootless Podman: set
`KIND_EXPERIMENTAL_PROVIDER=podman`. Ingress host ports default to
`CKAD_HTTP_PORT=8080` and `CKAD_HTTPS_PORT=8443`.

## Safety model — read before changing anything

Every exercise command runs against **one pinned context** (`$CKAD_CONTEXT`,
default `kind-ckad-prep`) through a **minified kubeconfig containing only that
context**. Consequences you must preserve:

- A session cannot reach a cluster it was not pointed at, even if an exercise
  runs `kubectl config use-context`.
- `require_context()` refuses any non-local context unless `CKAD_ALLOW_REMOTE=1`.
- `PROTECTED_NAMESPACES` (default, kube-system, kube-public, kube-node-lease,
  ingress-nginx) can never be deleted by a cleanup block or a solver.
- Each exercise gets its own namespace `ckad-<session[:8]>-<exercise>`, labelled
  `ckad-session=<id>` so teardown can find strays.

## Driving a session as an agent

Every `ckad agent` command prints one JSON object and nothing else.
Exit codes: `0` pass, `1` check failed, `2` usage/setup error.

```bash
uv run ckad agent start -n 5 -d configuration   # -> {"session": "agent-...", ...}
uv run ckad agent task                          # current exercise; never includes the solution
uv run ckad agent exec -- kubectl create cm foo --from-literal=a=b
uv run ckad agent submit                        # run the checks, score, advance
uv run ckad agent hint                          # one hint at a time (counted)
uv run ckad agent solution [--apply]            # marks the exercise assisted
uv run ckad agent skip
uv run ckad agent report [--trace]
uv run ckad agent end                            # kill the session's namespaces
```

`exec` runs inside the exercise namespace, so plain `kubectl get po` is already
scoped — do not add `-n`. Omit `-s/--session` to use the latest active session.
`submit --retry-on-fail` keeps a failed exercise open for another attempt.

## Validating the corpus

```bash
uv run ckad validate                    # static lint, no cluster
uv run ckad validate --live             # replay every exercise on the cluster
uv run ckad validate --live -d helm --json
```

Live replay runs each exercise **twice**:

| solver     | expected | meaning if it goes the other way        |
| ---------- | -------- | --------------------------------------- |
| `noop`     | fail     | `vacuous` — checks pass without the work |
| `solution` | pass     | `broken` — solution fails its own checks |

Statuses:

| status    | meaning |
| --------- | ------- |
| `sound`   | solution passes, noop fails — the exercise can tell right from wrong |
| `vacuous` | passes without the work being done; the checks assert too little |
| `broken`  | the canned solution does not satisfy its own checks |
| `manual`  | the solution cannot be replayed by a machine (see `needs_human`) |
| `unscoreable` | declared `scoreable: false`: nothing to inspect afterwards |
| `unsound` | inverted: fails when solved, passes when not |
| `error`   | the run itself failed (no cluster, timeout) |

`manual` is deliberately separate from `broken`: a solution that opens a shell
inside a container, dumps a manifest for the candidate to edit, or was scraped
from prose is not a broken exercise — it just cannot be auto-solved. Lint rule
`W016` reports the same thing statically, with the reason.

The control run uses its own namespace (`…-ctl`) and does not retry checks.
Both matter: a namespace deleted with `--wait=false` lingers in `Terminating`,
where it still answers `kubectl get` but silently accepts no writes, so reusing
it makes every subsequent run fail with "namespace not found".

`--no-control` skips the noop run (twice as fast, half the signal).

## Exercise shape

```yaml
- id: pod_design-29
  domain: pod_design
  task: Scale the deployment to 5 replicas
  setup:                     # prerequisites, run before the candidate starts
    - kubectl create deployment nginx --image=nginx:1.18.0 --replicas=2
  solution:                  # revealed on request; also what --solver=solution replays
    - kubectl scale deploy nginx --replicas=5
  verify:                    # the checks that score it
    - cmd: kubectl get deploy nginx -o jsonpath='{.spec.replicas}'
      equals: "5"
  cleanup:
    - kubectl delete deploy nginx --ignore-not-found
```

`setup` exists because the source markdown treats a domain as one long
session: an exercise relabels pods made three exercises ago, or rolls back a
deployment that needs three revisions to exist first. Every exercise here runs
in its own namespace, so it rebuilds its own prerequisites. Setup must be
idempotent -- it runs again whenever the exercise is reopened.

Each exercise also gets a working directory under the session, so `... >
pod.yaml` and `--from-file=config.txt` do not touch the directory ckad was run
from. Helm's repo list and cache are private to the exercise for the same
reason.

### Unscoreable exercises

```yaml
  scoreable: false
```

Some tasks change nothing an inspection can find afterwards: reading logs,
describing a resource, opening a shell, printing a token, or producing a pod
the quota refuses. An absence is equally true of doing nothing, so these are
labelled rather than given a check that passes either way. They are excluded
from scoring and reported separately by `ckad validate`.

## Overrides

Exercises are generated from markdown, so hand edits to
`src/ckad/exercises/*.yaml` are lost on the next `parse_exercises.py` run.
Corrections live in `overrides/<domain>.yaml` and are merged over the
generated corpus:

```yaml
pod_design-31:
  setup: [...]        # replaces the generated value
  verify: [...]
  extend_verify: []   # or append to it
  scoreable: false
```

`task`, `hints`, `setup`, `solution`, `verify`, `cleanup` and `scoreable` can
all be replaced; `extend_setup`, `extend_verify` and `extend_cleanup` append.
An override naming an exercise that does not exist is reported at generation
time, and a contract test fails on it.

## Writing checks

A `verify:` entry is a bare string or a mapping.

```yaml
verify:
  - kubectl get deploy web -o name                 # rc==0 AND non-empty (it is a query)
  - cmd: kubectl get deploy web -o jsonpath={.spec.replicas}
    equals: "3"
    timeout: 30        # retried until satisfied; k8s is eventually consistent
  - cmd: kubectl get po -l app=web -o name
    min_count: 3
  - cmd: kubectl get po web -o jsonpath={.status.phase}
    not_contains: Error
```

Operators: `rc`, `equals`, `contains`, `not_contains`, `matches` (regex),
`not_empty`, `empty`, `count`, `min_count`, plus `timeout`/`interval`.

Generous timeouts are right for practice -- a pod takes time to come up -- but
during a sweep every failing check would burn its whole window, so
`ckad validate --live` caps them (`--timeout`, default 15s).

**A bare string that is not an output query only asserts an exit code.**
`kubectl get po -n missing-ns` exits 0, so such a check can pass vacuously —
the linter flags these as `W010`. Prefer `-o name`/`-o jsonpath` or an explicit
expectation. `echo ...` entries are treated as manual checks and always pass.

## Tests

```bash
uv run pytest                    # unit + contract (offline, ~10s)
uv run pytest --live             # add the live tier
uv run pytest -m "not slow" --live
uv run ruff check src tests
```

Tests always run against a temporary `$CKAD_HOME`; they never touch `~/.ckad`.

A solution that assigns a shell variable runs as one script rather than a
subprocess per line, because the corpus is written the way the exam is sat:
`export ns="-n secret-ops"` on one line and `$ns` on the next. `k` is defined
as a shell function for every solution command for the same reason.

`tests/contract/test_corpus.py` holds **ratchets** on corpus quality. All of
them are currently at zero, so any regression fails the suite. A ratchet more
than 5 above the real count also fails, so they cannot quietly go slack.

## Re-generating exercises

```bash
uv run python parse_exercises.py ../../external/CKAD-exercises src/ckad/exercises
uv run ckad validate            # always lint after regenerating
```

## Teardown

```bash
uv run ckad kill <session-id>   # just the session's namespaces
scripts/cleanup.sh              # the whole kind cluster
```
