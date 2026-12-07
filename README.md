# CKAD Exam Reference

## Cheat Sheet

### Init
```bash
set -o vi

alias e=vim
alias c=clear
alias kg="k get"
alias kd="k describe"
alias kr="k run"
alias ke="k exec"
alias ka="k apply -f"
alias kc="k config"
alias kx="kc use-context"                                            # poor mans kubectx
alias kn="kc set-context --current --namespace"                      # poor mans kubens

del() { k delete "$@" --grace-period 0 --force; }                    # delete a resource without waiting
run() { kr tmp --image nginx:alpine --rm -it -- "$@"; }              # run a cmd in an existing pod
s() { ssh ckad$1; }                                                  # ssh into ckad scenario
p() { scp .bash_aliases ckad$1:~/; }                                 # scp custom aliases into remote

export do="-o yaml --dry-run=client"                                 # yaml template generation
export VIMINIT="set ai"                                              # set autoindent to work on remote
```

### History

| expression | meaning | example |
| --- | --- | --- |
| `!!` | last command | `sudo !!` |
| `!$` | last arg of prev cmd | `vim !$` |
| `!*` | all args of prev cmd | `cp !* ~/backup/` |
| `!^` | first arg of prev cmd | `cat !^` |
| `!:2` | 2nd word (0=cmd, 1=first arg…) | `echo !:2` |
| `!:2-4` | words 2 through 4 | `cp !:2-4 /tmp/` |
| `!:2*` | word 2 to end | `rm !:2*` |
| `!cmd` | last cmd starting with "cmd" | `!git` |
| `!?str?` | last cmd containing "str" | `!?kubectl?` |
| `^old^new` | quick substitution in last cmd | `^typo^fixed` |
| `!!:gs/a/b` | global substitution on last cmd | `!!:gs/dev/prd` |
| `!$:h` | head (dir component of last arg) | `cd !$:h` |
| `!$:t` | tail (filename component of last arg) | `echo !$:t` |
| `!$:r` | root (strip extension of last arg) | `mv !$ !$:r.bak` |
| `!$:e` | extension of last arg | `echo !$:e` |
| `!!:p` | print expanded cmd without executing | `!!:p` |

### Arguments

| expression | meaning | example |
| --- | --- | --- |
| `"${@:2}"` | all args from $2 onward | `f() { cmd "${@:2}"; }` |
| `"${@:2:3}"` | 3 args starting at $2 | `f() { cmd "${@:2:3}"; }` |
| `"${@:(-2)}"` | last 2 args | `f() { cmd "${@:(-2)}"; }` |
| `"${@:1:$#-1}"` | all args except last | `f() { cmd "${@:1:$#-1}"; }` |
| `$#` | arg count | `[ $# -lt 2 ] && exit 1` |
| `$0` | script / function name | `echo "Usage: $0 <file>"` |
| `"$@"` | all args preserved as separate words | `cmd "$@"` |
| `"$*"` | all args combined as single word (`$1 $2...`) | `echo "$*"` |

## Context & Namespace
```bash
kn <ns>              # switch namespace       — do FIRST on every question
kx <ctx>             # switch context         - rarely needed
kc view --minify     # verify current context - if unsure
```

## Pods
```bash
# Generate base yaml
kr pod1 --image=nginx $do > pod.yaml
kr pod1 --image=busybox $do --command -- sh -c "sleep 2d" > pod.yaml
e pod.yaml
ka pod.yaml

kg pod
kd pod
k logs pod1
k logs pod1 -c container-name        # multi-container pod
ke -it pod1 -- sh
ke -it deploy/frontend -- sh
ke deploy/frontend -- wget api:2222
del pod1

# Temporary pod for testing
run -- curl api:2222
run -- wget www.google.com
```

## Deployments
```bash
k create deploy nginx --image=nginx --replicas=3
k scale deploy nginx --replicas=5
k set image deploy/nginx nginx=nginx:1.25
k rollout status deploy/nginx
k rollout history deploy/nginx
k rollout history deploy/nginx --revision=3   # inspect specific revision image
k rollout undo deploy/nginx                   # undo to previous revision
k rollout undo deploy/nginx --to-revision=2
k edit deploy nginx                           # live edit, saves immediately
```

## Deployment Strategies
```bash
# Blue/Green — two full deployments, switch service selector
# 1. deploy v2 alongside v1 (different label e.g. version: v2)
# 2. k edit svc my-svc  →  change selector to point to v2
# 3. del old deployment when confirmed

# Canary — route small % of traffic to new version
# 1. deploy v2 with fewer replicas (e.g. 1 vs 9 for v1)
# 2. both deployments share same service selector label
# 3. gradually scale v2 up, v1 down
```

## CronJobs

```bash
k create cronjob backup --schedule="*/1 * * * *" --image=busybox -- sh -c 'date'
```

| Position | Field        | Range |
|----------|--------------|-------|
| 1        | Minute       | 0–59  |
| 2        | Hour         | 0–23  |
| 3        | Day of Month | 1–31  |
| 4        | Month        | 1–12  |
| 5        | Day of Week  | 0–6   |

| Char | Meaning | Example |
|------|---------|---------|
| `*`  | Every value | `*` |
| `,`  | List | `1,5` |
| `-`  | Range | `1-5` |
| `/`  | Step | `*/10` |

| Macro | Equivalent |
|-------|------------|
| `@yearly` / `@annually` | `0 0 1 1 *` |
| `@monthly` | `0 0 1 * *` |
| `@weekly` | `0 0 * * 0` |
| `@daily` / `@midnight` | `0 0 * * *` |
| `@hourly` | `0 * * * *` |

## ConfigMaps & Secrets
```bash
# ConfigMap
k create cm app-config --from-literal=KEY=val
k create cm web-config --from-file=index.html=/path/to/file   # key=filename

# Secret
k create secret generic app-secret --from-literal=user=test --from-literal=pass=pwd
```

## Labels & Annotations
```bash
kg pod -l app=v1
k label pod nginx app=v2 --overwrite
k annotate pod nginx description='desc'

# Bulk operations — modifies ALL matching pods in one shot
k label pod -l type=worker protected=true
k label pod -l type=runner protected=true
k annotate pod -l protected=true protected="do not delete this pod"
```

## RBAC
```bash
k create sa my-sa
k create role pod-reader --verb=get,list,watch --resource=pods
k create rolebinding rb --role=pod-reader --serviceaccount=default:my-sa
k auth can-i list pods --as=system:serviceaccount:default:my-sa

# ClusterRole / ClusterRoleBinding for cluster-wide access
k create clusterrole pod-reader --verb=get,list,watch --resource=pods
k create clusterrolebinding crb --clusterrole=pod-reader --serviceaccount=default:my-sa
```

## Services
```bash
# Expose pod or deployment
k expose pod nginx --port=80 --name=nginx-svc
k expose deploy nginx --port=80 --name=nginx-svc
k expose pod my-pod --name=my-svc --port=3333 --target-port=80

# Service types:
# ClusterIP    — internal only (default)
# NodePort     — exposes on every node IP:port (external, manual)
# LoadBalancer — cloud LB, includes NodePort (external, automatic)

# NodePort fields (outside→inside):
# nodePort: 30100  — external traffic hits node on this port
# port: 8080       — service listens on this port inside cluster
# targetPort: 80   — forwards to container on this port

# Fix selector mismatch (common exam issue):
kg svc my-svc -o yaml | grep -A3 selector   # check svc selector
kg pods --show-labels                        # check pod labels
k edit svc my-svc                            # fix selector to match pods

# DNS:
# within same namespace: curl api:2222
# cross-namespace:       curl api.venus:2222

kg endpoints my-svc
```

## Ingress
```bash
k create ingress my-ing --rule="host/path=svc:port"
kg ingress
kd ingress my-ing
```

## Observability
```bash
k logs pod1
k logs pod1 --previous                           # logs from crashed container
k logs pod1 -c container-name                    # specific container
k logs deploy/my-deploy -c sidecar-con           # sidecar logs
k top pod                                        # resource usage
k top pod --containers                           # per container
k top node
```

## Debug
```bash
kd pod nginx
kd pod nginx | grep -A5 Events     # most useful — shows what's wrong
k logs pod1 --previous             # logs from crashed container
kg pod nginx -o yaml > fix.yaml
e fix.yaml
del pod nginx && ka fix.yaml       # force recreate
kg events -n my-ns                 # cluster-wide events
k top pod                          # check resource usage
```

## Quick Ref
```bash
k explain pod.spec.containers
k explain job.spec
k explain networkpolicy.spec.egress
kg pod -o jsonpath='{.status.podIP}'
kg pods -o custom-columns=NAME:.metadata.name,IP:.status.podIP
kg pods --show-labels
kg all -n my-ns                    # get everything in namespace
k api-resources                    # list all resource types with shortnames
k api-resources --namespaced=true  # only namespaced resources
```

## Docker / Podman
```bash
# run sudo first
sudo -i 

# docker
docker build -t registry.example.com/image:tag /path
docker push registry.example.com/image:tag
docker ps

# podman
podman images
podman run -d --name my-container registry.example.com/image:tag
podman logs my-container > /path/to/logs
```

## Helm
```bash
helm repo add <n> <url>
helm repo update
helm search repo <chart> --versions              # find available versions
helm install <release> <chart>
helm install <release> <chart> --set replicaCount=2
helm upgrade <release> <chart>                   # upgrade to latest
helm delete <release>
helm list                                        # list all releases
helm list --pending                              # find stuck/broken releases
```

## Practice Tool

Interactive CKAD prep on a local kind cluster running the exam's Kubernetes
version, plus a testing framework that an agent (or CI) can drive without a
human at the keyboard. Full details in [AGENTS.md](AGENTS.md).

![Practice an exercise, then a mock exam, in the ckad terminal](docs/demo.gif)

### Quickstart

```bash
make sync                                        # dependencies
KIND_EXPERIMENTAL_PROVIDER=podman make cluster   # kind cluster; drop the variable with Docker
make doctor                                      # tools, cluster, corpus
uv run ckad run -d services                      # practise one domain
uv run ckad mock                                 # the 2-hour exam, 16 weighted tasks
uv run ckad run --review                         # redo what you failed
```

Each exercise opens a terminal like the exam's: bash in the exercise's working
directory, `k` aliased to kubectl (completion needs bash 4+: `brew install bash`),
history kept per exercise. Commands in that terminal:

| practice | mock | what it does |
| --- | --- | --- |
| `task` | `task`, `tasks` | show the task again; list all tasks and their state |
| `check` | | run the checks now and keep working |
| `submit` | `submit` | done, move on |
| `hint`, `solution` | | next hint (or the docs to read); the solution, marked assisted |
| | `flag`, `goto N` | move on and come back; jump to a task |
| `skip`, `quit` | `skip`, `quit` | give up on this one; end the session |

The mock is graded once, at the end, by inspecting the cluster, with partial
credit per requirement and a 66% pass mark, as the exam does. Its kubeconfig
is not pointed at the task's namespace: use `-n` like in the exam. Every task
can show task-specific links under Quick Reference in either mode.
The terminal mock gives time warnings at 30, 15, and 5 minutes remaining.
Use `--host-workflow` to rehearse entering each task's host with `ssh` and
returning to `base` with `exit`. These commands switch the local prompt while
keeping the task's pinned kubeconfig.
`--prompt` uses sequential prompts, and `--pin-namespace` points the
mock's kubeconfig at each task.

The [Linux Foundation technical instructions][ckad-technical] describe the
exam's host workflow. See the [exam UI guide][ckad-ui] for timer behavior and
the [allowed resources][ckad-resources] for documentation.

[ckad-technical]: https://docs.linuxfoundation.org/tc-docs/certification/tips-cka-and-ckad
[ckad-ui]: https://docs.linuxfoundation.org/tc-docs/certification/lf-handbook2/exam-user-interface/examui-performance-based-exams
[ckad-resources]: https://docs.linuxfoundation.org/tc-docs/certification/certification-resources-allowed

### Setup
```bash
uv sync
scripts/setup.sh                 # kind cluster 'ckad-prep' + metrics-server + ingress-nginx
uv run ckad doctor               # prerequisites, cluster health, corpus lint
```

`setup.sh` writes the cluster's credentials to its own kubeconfig,
`~/.kube/ckad-prep.yaml` (`CKAD_KUBECONFIG` overrides), and ckad uses that path
even before setup creates it. Setup refreshes the kind entries in
`~/.kube/config`; cleanup removes them after cluster deletion. Both preserve the
current context. Override the shared path with `CKAD_SHARED_KUBECONFIG` or set it
empty to disable updates. Cluster commands target `kind-${CKAD_CLUSTER_NAME:-ckad-prep}`. Rootless Podman: set
`KIND_EXPERIMENTAL_PROVIDER=podman`. Ingress host ports default to
`CKAD_HTTP_PORT=8080` and `CKAD_HTTPS_PORT=8443`.

### Practice

```bash
uv run ckad run                  # 10 random exercises, weighted by exam domain
uv run ckad run -n 5 -d config   # 5 from one domain
uv run ckad run --ids pod_design-b00,configuration-s03   # exactly these
uv run ckad run --review         # redo previous failures
uv run ckad run --seed 42        # reproducible selection
uv run ckad ls exercises -d helm # browse the corpus
```

### Sessions
```bash
uv run ckad sessions             # fzf picker to browse sessions
uv run ckad attach <id>          # resume from where you left off
uv run ckad kill [<id>]          # delete the session's k8s namespaces
uv run ckad ls                   # list sessions
uv run ckad results [<id>]       # scores, attempts, hints used (default: latest)
uv run ckad gc                   # kill sessions idle for 2+ days
```

### Agent-driven sessions

Every `ckad agent` command prints one JSON object; exit code 0 = pass, 1 = fail,
2 = setup error.

```bash
uv run ckad agent start -n 5 -d configuration
uv run ckad agent task                              # task text only, never the solution
uv run ckad agent exec -- kubectl create cm foo --from-literal=a=b
uv run ckad agent submit                            # run checks, score, advance
uv run ckad agent report
```

### Validating the exercises
```bash
uv run ckad validate             # static lint, no cluster needed
uv run ckad validate --live      # replay every exercise against the cluster
```

Live validation runs each exercise twice: once doing nothing (the checks must
fail) and once replaying the canned solution (the checks must pass). An exercise
that passes without the work being done is reported as `vacuous`; one whose
solution needs a human (a shell inside a container, a manifest to hand-edit) is
reported as `manual` rather than `broken`.

Tasks that change nothing an inspection can find afterwards -- reading logs,
describing a resource, printing a token -- are marked `scoreable: false` and
reported as `unscoreable`, rather than carrying a check that would pass
whatever you did.

Hand-written corrections live in `overrides/<domain>.yaml` and are merged over
the generated corpus, so regenerating does not discard them.

### Tests
```bash
uv run pytest                    # unit + contract, offline
uv run pytest --live             # adds the live tier
uv run ruff check src tests
```

### Safety

Sessions run against one pinned context (`$CKAD_CONTEXT`, default
`kind-ckad-prep`) through a kubeconfig containing only that context. Non-local
contexts are refused unless `CKAD_ALLOW_REMOTE=1`, and `default`, `kube-system`,
`kube-public`, `kube-node-lease` and `ingress-nginx` can never be deleted.

### Teardown
```bash
uv run ckad kill <id>            # one session's namespaces
scripts/cleanup.sh               # the whole kind cluster
```

### License

MIT (see [LICENSE](LICENSE)). The base exercise corpus is derived from
[dgkanatsios/CKAD-exercises](https://github.com/dgkanatsios/CKAD-exercises) (MIT).
