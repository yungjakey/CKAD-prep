"""The exercise generator: name extraction, prose rejection, overrides."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import parse_exercises as P  # noqa: E402


class TestPositionalArgs:
    def test_flags_before_the_name_are_skipped(self):
        # the bug that produced `kubectl get po --restart=Never`
        assert P.resource_name("kubectl run --restart=Never nginx --image=nginx", "run") == "nginx"

    def test_separate_value_flags_consume_their_value(self):
        assert P.resource_name("kubectl run -n web nginx --image=nginx", "run") == "nginx"

    def test_container_argv_after_double_dash_is_ignored(self):
        assert P.resource_name("kubectl run busybox --image=busybox -- env", "run") == "busybox"

    def test_multi_word_verbs(self):
        cmd = "kubectl create configmap options --from-literal=var5=val5"
        assert P.resource_name(cmd, "create", "configmap") == "options"

    def test_secret_type_sits_between_verb_and_name(self):
        cmd = "kubectl create secret generic mysecret --from-literal=a=b"
        assert P.resource_name(cmd, "create", "secret", "generic") == "mysecret"

    def test_missing_verb_returns_none(self):
        assert P.resource_name("kubectl get po", "create", "deploy") is None

    def test_unbalanced_quotes_do_not_raise(self):
        assert P.positional_args("kubectl run x --image='nginx") is not None


class TestIsCommand:
    @pytest.mark.parametrize("line", [
        "kubectl get po", "helm install x y", "export ns=web", "for i in 1 2; do",
        "printf 'a' > f.txt",
    ])
    def test_commands(self, line):
        assert P.is_command(line)

    @pytest.mark.parametrize("line", [
        "you could also just do kubectl scale",
        "Error from server (Forbidden): pods is forbidden",
        "replicaCount: 1",
        "or",
        "# a comment",
        "",
    ])
    def test_prose_output_and_comments_are_not_commands(self, line):
        assert not P.is_command(line)


class TestCleanSolutionLines:
    def test_comments_stay_comments(self):
        # stripping the '#' turned explanations into solution steps
        out = P.clean_solution_lines(["# you could also just do kubectl scale"])
        assert out == ["# you could also just do kubectl scale"]

    def test_prose_is_dropped(self):
        assert P.clean_solution_lines(["Error from server (Forbidden): nope"]) == []

    def test_commands_are_kept(self):
        assert P.clean_solution_lines(["kubectl get po"]) == ["kubectl get po"]

    def test_trailing_comment_is_stripped_from_a_command(self):
        assert P.clean_solution_lines(["kubectl get po  # look at it"]) == ["kubectl get po"]

    def test_heredocs_are_kept_whole(self):
        block = "kubectl apply -f - <<EOF\napiVersion: v1\nEOF"
        assert P.clean_solution_lines([block]) == [block]


class TestInferSetup:
    def test_data_file_is_created(self):
        setup = P.infer_setup(["kubectl create cm c --from-file=config.txt"])
        assert setup and "config.txt" in setup[0]

    def test_env_file_is_created(self):
        setup = P.infer_setup(["kubectl create cm c --from-env-file=config.env"])
        assert "config.env" in setup[0]

    def test_a_file_the_solution_writes_is_not_recreated(self):
        setup = P.infer_setup(["kubectl get cm -o yaml > config.txt",
                               "kubectl create cm c --from-file=config.txt"])
        assert setup == []

    def test_manifests_are_left_for_the_candidate(self):
        # creating pod.yaml would solve the exercise
        assert P.infer_setup(["kubectl create -f pod.yaml"]) == []


class TestInferVerify:
    def test_check_carries_an_expectation(self):
        checks = P.infer_verify([["kubectl create ns web"]])
        assert checks[0]["cmd"].startswith("kubectl get ns web")
        assert checks[0]["equals"] == "Active"

    def test_configmap_check_asserts_the_literal(self):
        checks = P.infer_verify([["kubectl create cm config --from-literal=foo=lala"]])
        assert checks[0]["contains"] == "lala"

    def test_redirected_command_is_not_used_as_a_check(self):
        # its stdout goes to the file, so the check would assert against nothing
        checks = P.infer_verify([["kubectl get sa default -o yaml > sa.yaml"]])
        assert all(">" not in c["cmd"] for c in checks if isinstance(c, dict))

    def test_bare_list_is_not_used_as_a_check(self):
        checks = P.infer_verify([["kubectl get po"]])
        assert checks == ["echo 'Verify manually'"]

    def test_comments_are_ignored(self):
        assert P.infer_verify([["# kubectl create ns web"]]) == ["echo 'Verify manually'"]


class TestOverrides:
    def test_replace_keys(self, tmp_path):
        (tmp_path / "x.yaml").write_text(
            "ex-1:\n  verify:\n    - cmd: kubectl get po web\n  scoreable: false\n")
        overrides = P.load_overrides(tmp_path)
        exercises = [{"id": "ex-1", "verify": ["old"], "setup": []}]
        P.apply_overrides(exercises, overrides)
        assert exercises[0]["verify"] == [{"cmd": "kubectl get po web"}]
        assert exercises[0]["scoreable"] is False

    def test_extend_keys_append(self, tmp_path):
        (tmp_path / "x.yaml").write_text("ex-1:\n  extend_verify:\n    - kubectl get svc web\n")
        exercises = [{"id": "ex-1", "verify": ["kubectl get po web"]}]
        P.apply_overrides(exercises, P.load_overrides(tmp_path))
        assert exercises[0]["verify"] == ["kubectl get po web", "kubectl get svc web"]

    def test_unknown_ids_are_reported(self, tmp_path, capsys):
        (tmp_path / "x.yaml").write_text("ex-nope:\n  scoreable: false\n")
        P.apply_overrides([{"id": "ex-1"}], P.load_overrides(tmp_path))
        assert "unknown exercises" in capsys.readouterr().out

    def test_missing_directory_is_fine(self, tmp_path):
        assert P.load_overrides(tmp_path / "nothing") == {}


class TestOverridesMatchTheCorpus:
    def test_every_override_targets_a_real_exercise(self):
        from ckad.exercises import by_id
        unknown = set(P.load_overrides()) - set(by_id())
        assert not unknown, f"overrides for exercises that do not exist: {sorted(unknown)}"
