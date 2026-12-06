#!/usr/bin/env python3
"""Parse CKAD-exercises markdown into structured YAML exercise definitions.

The markdown is written for humans: solution blocks mix commands with prose,
command output and YAML fragments. Three rules keep the generated corpus
machine-checkable:

1. A solution entry is a command or a comment -- never prose. Explanatory text
   stays commented so it still renders, but is skipped on replay.
2. Resource names are read from positional arguments, so a flag written before
   the name (`kubectl run --restart=Never nginx`) cannot be mistaken for it.
3. Generated checks carry an expectation (`equals`, `contains`, ...), not just
   an exit code -- `kubectl get po -n empty-ns` exits 0 and would otherwise
   pass without the work being done.
"""

import os
import re
import shlex
import sys
from pathlib import Path

import yaml

DOMAINS = {
    "a.core_concepts":        ("core_concepts", "Core Concepts", 13),
    "b.multi_container_pods": ("multi_container_pods", "Multi-container Pods", 10),
    "c.pod_design":           ("pod_design", "Pod Design", 20),
    "d.configuration":        ("configuration", "Configuration", 18),
    "e.observability":        ("observability", "Observability", 18),
    "f.services":             ("services_networking", "Services & Networking", 13),
    "g.state":                ("state_persistence", "State Persistence", 8),
    "h.helm":                 ("helm", "Helm", 0),
    "i.crd":                  ("crd", "Custom Resource Definitions", 0),
}

# a solution line must start with one of these to be treated as a command
COMMAND_HEADS = {
    "kubectl", "k", "helm", "docker", "podman", "curl", "wget", "echo", "printf",
    "cat", "sleep", "export", "for", "while", "if", "do", "done", "fi", "then",
    "sed", "awk", "grep", "sort", "head", "tail", "cut", "base64", "openssl",
    "mkdir", "touch", "true", "false", "kubeadm", "crictl",
}
ASSIGNMENT = re.compile(r"^\w+=")
HEREDOC = re.compile(r"<<-?\s*'?(\w+)'?")

# flags whose value is a separate argument, so it is not a positional name
SEPARATE_VALUE_FLAGS = {
    "-n", "--namespace", "-o", "--output", "-l", "--selector", "--image", "--port",
    "--replicas", "--schedule", "--type", "--from-file", "--from-literal", "--restart",
    "--template", "-f", "--filename", "--target-port", "--tcp", "--labels", "--overrides",
    "--serviceaccount", "-c", "--container", "--field-selector", "--for", "--timeout",
    "--from-env-file", "--cert", "--key", "--docker-server", "--docker-username",
}


def positional_args(cmd: str) -> list[str]:
    """Positional arguments of a shell command, with flags and their values removed."""
    try:
        tokens = shlex.split(cmd, comments=False)
    except ValueError:
        tokens = cmd.split()
    out: list[str] = []
    skip_next = False
    for tok in tokens:
        if tok == "--":
            break                       # everything after is the container's argv
        if skip_next:
            skip_next = False
            continue
        if tok.startswith("-"):
            if "=" not in tok and tok in SEPARATE_VALUE_FLAGS:
                skip_next = True
            continue
        out.append(tok)
    return out


def resource_name(cmd: str, *verbs: str) -> str | None:
    """The name argument following a verb sequence, e.g. ('create', 'configmap')."""
    args = positional_args(cmd)
    n = len(verbs)
    for i in range(len(args) - n):
        if tuple(args[i:i + n]) == verbs:
            candidate = args[i + n]
            if candidate and not candidate.startswith("-"):
                return candidate
    return None


def namespace_of(cmd: str) -> str | None:
    m = re.search(r"(?:^|\s)(?:-n|--namespace)[=\s]+(\S+)", cmd)
    return m.group(1).strip("'\"") if m else None


def is_command(line: str) -> bool:
    """True when the line is a shell command rather than prose or output."""
    s = line.strip()
    if not s or s.startswith("#"):
        return False
    if ASSIGNMENT.match(s):
        return True
    head = s.split()[0].strip("$")
    return head in COMMAND_HEADS


# -- section extraction (unchanged behaviour) --

def extract_sections(md_text):
    sections = []
    current = None
    for line in md_text.splitlines():
        if line.startswith("### "):
            if current:
                sections.append(current)
            current = {"title": line[4:].strip(), "lines": []}
        elif current is not None:
            current["lines"].append(line)
    if current:
        sections.append(current)
    return sections


def extract_hints(section_lines):
    hints = []
    for line in section_lines:
        m = re.search(r'kubernetes\.io.*?\[([^\]]+)\]\(([^)]+)\)', line)
        if m:
            hints.append(f"{m.group(1)}: {m.group(2)}")
    return hints


def extract_solution(section_lines):
    """Bash blocks inside <details>, with heredocs kept as single entries."""
    in_details = in_code = False
    code_lang = None
    blocks, current, heredoc_end, heredoc_buf = [], [], None, []

    for line in section_lines:
        if "<details>" in line:
            in_details = True
            continue
        if "</details>" in line:
            in_details = False
            if current:
                blocks.append(current)
                current = []
            continue
        if not in_details:
            continue

        if not in_code and ("```bash" in line or "```sh" in line):
            in_code, code_lang = True, "bash"
            continue
        if not in_code and ("```yaml" in line or "```YAML" in line):
            in_code, code_lang = True, "yaml"
            continue
        if "```" in line and in_code:
            in_code, code_lang = False, None
            if current:
                blocks.append(current)
                current = []
            continue
        if not (in_code and code_lang == "bash"):
            continue

        stripped = line.rstrip()
        if heredoc_end is not None:
            heredoc_buf.append(stripped)
            if stripped.strip() == heredoc_end:
                current.append("\n".join(heredoc_buf))
                heredoc_end, heredoc_buf = None, []
            continue

        m = HEREDOC.search(stripped)
        if m and stripped.strip():
            heredoc_end, heredoc_buf = m.group(1), [stripped.strip()]
            continue
        if stripped.strip():
            current.append(stripped.strip())

    if current:
        blocks.append(current)
    return blocks


def clean_solution_lines(raw_lines):
    """Keep commands; keep explanations as comments; drop prose and output.

    Explanatory text used to have its leading '#' stripped whenever it mentioned
    kubectl, which turned sentences like "you could also just do kubectl scale"
    into solution steps. Comments now stay comments.
    """
    cleaned = []
    for raw in raw_lines:
        line = raw.strip()
        if not line:
            continue
        if "\n" in raw:                       # a heredoc: keep it whole
            cleaned.append(raw)
            continue
        if line.startswith("#"):
            body = line.lstrip("#").strip()
            if body:
                cleaned.append(f"# {body}")
            continue
        if not is_command(line):
            continue                          # prose, YAML fragment or captured output
        if "  #" in line:                     # trailing comment on a command
            code = line[:line.index("  #")].strip()
            if code:
                line = code
        cleaned.append(line)
    return cleaned


# -- setup: prerequisite files an exercise reads but never creates --

FROM_FILE = re.compile(r"--from-file[=\s]+(?:[\w.-]+=)?(\S+)")
FROM_ENV_FILE = re.compile(r"--from-env-file[=\s]+(\S+)")
REDIRECT = re.compile(r">\s*(\S+)")

SAMPLE_FILE = "printf 'key1=value1\\nkey2=value2\\n' > {name}"
SAMPLE_ENV_FILE = "printf 'VAR1=value1\\nVAR2=value2\\n' > {name}"


def infer_setup(commands):
    """Create the data files a solution reads.

    Only data files (--from-file / --from-env-file) are generated. A manifest
    the candidate is meant to write (`-f pod.yaml`) is deliberately left alone:
    creating it would solve the exercise.
    """
    created = {m.group(1).strip("'\"") for c in commands for m in [REDIRECT.search(c)] if m}
    setup, seen = [], set()
    for cmd in commands:
        if cmd.startswith("#"):
            continue
        for pattern, template in ((FROM_ENV_FILE, SAMPLE_ENV_FILE), (FROM_FILE, SAMPLE_FILE)):
            for m in pattern.finditer(cmd):
                name = m.group(1).strip("'\"")
                if "=" in name:
                    name = name.rsplit("=", 1)[1]
                if (not name or name in created or name in seen
                        or name.startswith(("$", "/", "-"))):
                    continue
                seen.add(name)
                setup.append(template.format(name=name))
    return setup


# -- verify: checks that assert something, not just exit status --

def _check(cmd, **expect):
    return {"cmd": cmd, **expect}


def _literal_values(cmd):
    """Values passed via --from-literal=k=v, usable as content assertions."""
    return [m.group(2) for m in re.finditer(r"--from-literal[=\s]+([\w.-]+)=(\S+)", cmd)]


def infer_verify(solution_blocks):
    checks, seen = [], set()

    def add(check):
        key = check["cmd"]
        if key not in seen:
            seen.add(key)
            checks.append(check)

    for block in solution_blocks:
        for cmd in block:
            if cmd.startswith("#") or "\n" in cmd:
                continue
            ns = namespace_of(cmd)
            suffix = f" -n {ns}" if ns else ""

            name = resource_name(cmd, "run")
            if name and "--rm" not in cmd:
                add(_check(f"kubectl get po {name}{suffix} -o jsonpath='{{.status.phase}}'",
                           matches="Running|Succeeded", timeout=90))
                continue

            for verbs in (("create", "deploy"), ("create", "deployment")):
                name = resource_name(cmd, *verbs)
                if name:
                    add(_check(f"kubectl get deploy {name}{suffix} -o jsonpath='{{.status.readyReplicas}}'",
                               matches=r"^[1-9]", timeout=120))
                    break
            else:
                name = None
            if name:
                continue

            for verbs, kind, path in (
                (("create", "cm"), "cm", "{.data}"),
                (("create", "configmap"), "cm", "{.data}"),
                (("create", "secret"), None, "{.data}"),
                (("create", "job"), "job", "{.metadata.name}"),
                (("create", "cronjob"), "cj", "{.spec.schedule}"),
                (("create", "cj"), "cj", "{.spec.schedule}"),
                (("create", "sa"), "sa", "{.metadata.name}"),
                (("create", "serviceaccount"), "sa", "{.metadata.name}"),
                (("create", "quota"), "quota", "{.spec.hard}"),
                (("create", "role"), "role", "{.rules}"),
                (("create", "rolebinding"), "rolebinding", "{.subjects}"),
            ):
                if verbs == ("create", "secret"):
                    # `kubectl create secret generic NAME` -- the type sits between
                    name = resource_name(cmd, "create", "secret", "generic") \
                        or resource_name(cmd, "create", "secret", "tls") \
                        or resource_name(cmd, "create", "secret", "docker-registry")
                    kind = "secret"
                else:
                    name = resource_name(cmd, *verbs)
                if not name:
                    continue
                values = _literal_values(cmd)
                check = _check(f"kubectl get {kind} {name}{suffix} -o jsonpath='{path}'", not_empty=True)
                if values and path == "{.data}" and kind == "cm":
                    check = _check(f"kubectl get cm {name}{suffix} -o jsonpath='{path}'",
                                   contains=values[0])
                add(check)
                break
            else:
                name = None
            if name:
                continue

            name = resource_name(cmd, "create", "ns") or resource_name(cmd, "create", "namespace")
            if name:
                add(_check(f"kubectl get ns {name} -o jsonpath='{{.status.phase}}'", equals="Active"))
                continue

            if cmd.startswith("kubectl expose") or "create svc" in cmd or "create service" in cmd:
                m = re.search(r"--name[=\s]+(\S+)", cmd)
                svc = m.group(1) if m else (resource_name(cmd, "create", "svc")
                                            or resource_name(cmd, "create", "service"))
                if svc:
                    add(_check(f"kubectl get svc {svc}{suffix} -o name", contains=f"service/{svc}"))
                    continue

            if cmd.startswith("kubectl autoscale"):
                add(_check(f"kubectl get hpa{suffix} -o name", not_empty=True))
                continue

            if cmd.startswith("helm install") or cmd.startswith("helm upgrade"):
                release = resource_name(cmd, "install") or resource_name(cmd, "upgrade")
                if release:
                    add(_check(f"helm status {release}{suffix} -o json", contains='"status":"deployed"',
                               timeout=120))
                    continue

            # an explicit get/describe in the solution is a usable check, but only
            # when it queries a named resource: a bare list succeeds on an empty
            # cluster. A redirected command is never a check -- its stdout goes
            # to the file, so the check would assert against nothing.
            if cmd.startswith(("kubectl get ", "kubectl describe ")) and ">" not in cmd:
                args = positional_args(cmd)
                if len(args) >= 4:                     # kubectl get KIND NAME
                    add(_check(cmd, not_empty=True) if "-o" in cmd else _check(cmd))

    return checks or ["echo 'Verify manually'"]


# -- cleanup --

def infer_cleanup(solution_blocks):
    cleanup, seen = [], set()

    def add(cmd):
        if cmd not in seen:
            seen.add(cmd)
            cleanup.append(cmd)

    namespaced = []
    for block in solution_blocks:
        for cmd in block:
            if cmd.startswith("#") or "\n" in cmd:
                continue
            ns = namespace_of(cmd)
            suffix = f" -n {ns}" if ns else ""

            if cmd.startswith("kubectl delete"):
                add(cmd)
                continue

            name = resource_name(cmd, "create", "ns") or resource_name(cmd, "create", "namespace")
            if name and name != "default":
                namespaced.append(name)
                add(f"kubectl delete ns {name} --ignore-not-found")
                continue

            name = resource_name(cmd, "run")
            if name and "--rm" not in cmd:
                add(f"kubectl delete po {name}{suffix} --ignore-not-found")
                continue

            for verbs, kind in (
                (("create", "deploy"), "deploy"), (("create", "deployment"), "deploy"),
                (("create", "cm"), "cm"), (("create", "configmap"), "cm"),
                (("create", "job"), "job"), (("create", "cronjob"), "cj"), (("create", "cj"), "cj"),
                (("create", "sa"), "sa"), (("create", "serviceaccount"), "sa"),
                (("create", "quota"), "quota"), (("create", "role"), "role"),
                (("create", "rolebinding"), "rolebinding"),
            ):
                name = resource_name(cmd, *verbs)
                if name:
                    add(f"kubectl delete {kind} {name}{suffix} --ignore-not-found")
                    break
            else:
                name = None
            if name:
                continue

            for verbs in (("create", "secret", "generic"), ("create", "secret", "tls"),
                          ("create", "secret", "docker-registry")):
                name = resource_name(cmd, *verbs)
                if name:
                    add(f"kubectl delete secret {name}{suffix} --ignore-not-found")
                    break
            if name:
                continue

            m = re.search(r"--name[=\s]+(\S+)", cmd)
            if m and (cmd.startswith("kubectl expose") or "create svc" in cmd):
                add(f"kubectl delete svc {m.group(1)}{suffix} --ignore-not-found")
                continue

            if cmd.startswith("kubectl autoscale"):
                add("kubectl delete hpa --all --ignore-not-found")
                continue

            release = None
            if cmd.startswith("helm install"):
                release = resource_name(cmd, "install")
            if release:
                add(f"helm uninstall {release}{suffix} --ignore-not-found")
                continue

            m = re.search(r"kubectl taint node\s+(\S+)\s+(\S+)", cmd)
            if m:
                add(f"kubectl taint node {m.group(1)} {m.group(2)}- 2>/dev/null || true")

    return cleanup or ["echo 'No cleanup needed'"]


# -- assembly --

def is_trivial_query(title, solution_blocks):
    all_cmds = " ".join(" ".join(b) for b in solution_blocks)
    has_creation = any(kw in all_cmds for kw in [
        "kubectl create", "kubectl run", "kubectl apply", "kubectl expose",
        "kubectl label", "kubectl taint", "kubectl autoscale", "kubectl set",
    ])
    is_query = any(kw in title.lower() for kw in [
        "get ", "show ", "display ", "view ", "describe ", "check ", "see ", "confirm ",
    ])
    return is_query and not has_creation


def should_merge_with_previous(current_title, prev_title):
    ct, pt = current_title.lower(), prev_title.lower()
    query_keywords = ["display its", "show its", "view the", "check the",
                      "get the", "see its", "confirm"]
    if any(kw in ct for kw in query_keywords):
        return True
    if "persistentvolumeclaim" in ct and "persistentvolume" in pt and "second pod" not in ct:
        return True
    if "busybox pod" in ct and "persistentvolumeclaim" in pt and "copy" not in ct:
        return True
    if "second pod" in ct and "busybox" in pt and "persistentvolumeclaim" in pt:
        return True
    return "delete the pod" in ct and "mount" in ct


def parse_file(filepath):
    with open(filepath) as f:
        md_text = f.read()

    stem = Path(filepath).stem
    if stem not in DOMAINS:
        return []

    domain_id, domain_name, weight = DOMAINS[stem]
    exercises = []

    for i, section in enumerate(extract_sections(md_text)):
        title, lines = section["title"], section["lines"]
        if len(lines) < 2 or (title.startswith("[") and "](#" in title):
            continue

        solution_blocks = extract_solution(lines)
        if not solution_blocks:
            continue
        cleaned = [b for b in (clean_solution_lines(b) for b in solution_blocks) if b]
        if not cleaned or not any(not c.startswith("#") for b in cleaned for c in b):
            continue

        flat = [c for block in cleaned for c in block]
        exercises.append({
            "id": f"{domain_id}-{i:02d}",
            "domain": domain_id,
            "domain_name": domain_name,
            "weight": weight,
            "title": title,
            "task": title,
            "hints": extract_hints(lines)[:3],
            "setup": infer_setup(flat),
            "solution": flat,
            "verify": infer_verify(cleaned),
            "cleanup": infer_cleanup(cleaned),
        })

    return exercises


def merge_sequential(exercises):
    if not exercises:
        return exercises
    merged = [exercises[0]]
    for ex in exercises[1:]:
        prev = merged[-1]
        if should_merge_with_previous(ex["title"], prev["title"]):
            prev["title"] += f" -> {ex['title']}"
            prev["solution"].append(f"# Then: {ex['title']}")
            prev["solution"].extend(ex["solution"])
            prev["verify"].extend(v for v in ex["verify"] if v not in prev["verify"])
            prev["cleanup"].extend(c for c in ex["cleanup"] if c not in prev["cleanup"])
            prev["setup"].extend(s for s in ex["setup"] if s not in prev["setup"])
        else:
            merged.append(ex)
    return merged


def load_authored(path="authored"):
    """Exercises written by hand, not derived from the markdown.

    The upstream markdown is lopsided against the exam's own weighting -- it
    spends 41 exercises on pod design and one on multi-container pods, which
    is 10% of the exam. Exercises added here fill those gaps. Each file is a
    list of exercise mappings in the same shape as the generated ones.
    """
    root = Path(path)
    if not root.exists():
        return []
    out = []
    for f in sorted(root.glob("*.yaml")):
        out.extend(yaml.safe_load(f.read_text()) or [])
    return out


def load_overrides(path="overrides"):
    """Hand-written corrections, merged over the generated exercises.

    Generated checks can only be as good as what the markdown states. Where an
    exercise needs prerequisites the markdown assumes from an earlier exercise,
    or a check the generator cannot infer, it is written here so regenerating
    the corpus does not discard it.

    A mapping per exercise id. `setup`, `verify` and `cleanup` replace the
    generated value; `extend_setup`, `extend_verify` and `extend_cleanup`
    append to it.
    """
    root = Path(path)
    if not root.exists():
        return {}
    merged = {}
    for f in sorted(root.glob("*.yaml")):
        data = yaml.safe_load(f.read_text()) or {}
        for ex_id, spec in data.items():
            merged.setdefault(ex_id, {}).update(spec)
    return merged


def apply_overrides(exercises, overrides):
    applied = set()
    for ex in exercises:
        spec = overrides.get(ex["id"])
        if not spec:
            continue
        applied.add(ex["id"])
        for key in ("task", "setup", "verify", "cleanup", "solution", "hints", "scoreable"):
            if key in spec:
                ex[key] = spec[key]
        for key in ("setup", "verify", "cleanup"):
            extra = spec.get(f"extend_{key}")
            if extra:
                ex[key] = list(ex.get(key) or []) + list(extra)
    unknown = set(overrides) - {ex["id"] for ex in exercises}
    if unknown:
        print(f"  WARNING: overrides for unknown exercises: {sorted(unknown)}")
    return applied


def main():
    repo_path = sys.argv[1] if len(sys.argv) > 1 else "../../external/CKAD-exercises"
    out_dir = sys.argv[2] if len(sys.argv) > 2 else "exercises"
    os.makedirs(out_dir, exist_ok=True)

    all_exercises = []
    for md_file in sorted(Path(repo_path).glob("*.md")):
        if md_file.name in ("README.md", "LICENSE", "CODE_OF_CONDUCT.md", "j.podman.md"):
            continue
        exercises = merge_sequential(parse_file(str(md_file)))
        all_exercises.extend(exercises)
        print(f"  {md_file.name}: {len(exercises)} exercises")

    authored = load_authored()
    if authored:
        all_exercises.extend(authored)
        print(f"  {len(authored)} authored exercise(s)")

    overrides = load_overrides()
    if overrides:
        applied = apply_overrides(all_exercises, overrides)
        print(f"  applied {len(applied)} override(s)")

    by_domain = {}
    for ex in all_exercises:
        by_domain.setdefault(ex["domain"], []).append(ex)

    for domain_id, domain_exercises in sorted(by_domain.items()):
        out_path = os.path.join(out_dir, f"{domain_id}.yaml")
        with open(out_path, "w") as f:
            yaml.dump(domain_exercises, f, default_flow_style=False, sort_keys=False,
                      allow_unicode=True)
        print(f"  -> {out_path} ({len(domain_exercises)} exercises)")

    index = [{"id": ex["id"], "domain": ex["domain"], "title": ex["title"], "weight": ex["weight"]}
             for ex in all_exercises]
    with open(os.path.join(out_dir, "index.yaml"), "w") as f:
        yaml.dump(index, f, default_flow_style=False, sort_keys=False)

    print(f"\nTotal: {len(all_exercises)} exercises across {len(by_domain)} domains")


if __name__ == "__main__":
    main()
