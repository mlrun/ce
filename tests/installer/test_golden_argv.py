# Copyright 2025 Iguazio
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""End-to-end argv expectations: what the installer asks the cluster to do, for real runs.

This replaces the differential harness. That harness ran install.sh and install.py side by
side and compared the calls they made; once the bash script is gone there is no second
implementation to compare against, so the calls are recorded here instead. The expectations
in golden/ were generated while both still existed and were confirmed identical to the bash
output, so they carry the same authority the oracle did.

The unit suites patch the helm/kubectl wrappers and check one function. This runs the whole
program as a subprocess against stub binaries, so it catches what those cannot: a flag that
parses correctly but never reaches helm, a step that runs in the wrong order, an argument
dropped between layers.

Regenerate after an intentional change:

    make installer-test-golden-update

and read the diff as the reviewable part of your PR — every changed line is a change in what
the installer does to somebody's cluster.
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = Path(__file__).parent / "golden"
STUB = Path(__file__).parent / "stub.py"

# Inherited from the differential matrix. Add a case whenever a flag gains behaviour that
# reaches helm or kubectl. Refusals belong here too: how the installer declines is as much a
# contract as how it succeeds.
CASES = [
    # Baseline and component toggles
    "--dry-run",
    "--dry-run --disable-spark",
    "--dry-run --disable-mpi",
    "--dry-run --disable-model-monitoring",
    "--dry-run --disable-system-monitoring",
    "--dry-run --disable-spark --disable-mpi --disable-model-monitoring "
    "--disable-system-monitoring",
    # otel: the four-state fold, where left-to-right order is the whole point
    "--dry-run --enable-otel",
    "--dry-run --enable-otel off",
    "--dry-run --enable-otel collector",
    "--dry-run --enable-otel full",
    "--dry-run --enable-otel collector --enable-otel-instrumentation",
    "--dry-run --enable-otel-instrumentation --enable-otel collector",
    "--dry-run --enable-otel off --enable-otel-operator",
    "--dry-run --enable-otel-operator --enable-otel-collector",
    # Ingress, with and without an explicit class
    "--dry-run --enable-ingress",
    "--dry-run --enable-ingress traefik",
    # Local registry, which changes the registry URL and the secret's contents. Behind the
    # ingress on the default localhost it is refused: registry.localhost is each pod itself.
    "--dry-run --local-registry",
    "--dry-run --local-registry --enable-ingress",
    "EXTERNAL_HOST_ADDRESS=host.docker.internal --dry-run --local-registry --enable-ingress",
    # Secret and validator skips
    "--dry-run --skip-secret",
    "--dry-run --skip-validators",
    "--dry-run --skip-secret --skip-validators",
    # Chart selection
    "--dry-run --ce-version 0.11.0",
    # A first install has nothing to migrate, so the request is dropped with a warning.
    "--dry-run --trigger-migrations",
    "--dry-run --devel",
    "--dry-run --devel --ce-version 0.11.0",
    # Config file and values file. The combined case is the one worth having: --config
    # resolves to --set and -f to --values, helm applies --set last, so the config's values
    # must win over the same keys in the values file.
    "--dry-run --config tests/installer/fixtures/ce-config.yaml",
    "--dry-run -f tests/installer/fixtures/values.yaml",
    "--dry-run --config tests/installer/fixtures/ce-config.yaml "
    "-f tests/installer/fixtures/values.yaml",
    "--dry-run --config tests/installer/fixtures/nonexistent.yaml",
    # --local-registry names the registry, so it wins over the values file's.
    "--dry-run --local-registry -f tests/installer/fixtures/values.yaml",
    # Uninstall, including the destructive path and its dry runs. The dry-run pair is the
    # point of the group: --dry-run was read only on the install path, so these two used to
    # record a real `helm uninstall` and real PVC/PV deletes.
    "uninstall",
    "uninstall --hard-clean",
    "uninstall --dry-run",
    "uninstall --hard-clean --dry-run",
    "uninstall --hard-clean --delete-namespace",
    # Refusals: the installer must keep declining these, and for the same reason
    "--hard-clean",
    "badverb",
    "--chart-path",
    "--ce-version 0.11.0 --chart-path ./charts/mlrun-ce",
    "--enable-otel bogus",
    # A typo in a safety flag must not reach the cluster. install.sh warned and installed
    # for real; the recorded calls here are the proof that nothing runs.
    "--dry-rnu",
    # A single-dash option following an optional-value flag is an option, not the value.
    "--dry-run --enable-ingress -f tests/installer/fixtures/values.yaml",
    # Multi-namespace installs. The cluster state each needs is in MODE_ENV below.
    "--dry-run --mode controller",
    "--dry-run --mode app",
    "--dry-run --mode app --controller-namespace platform",
    "NAMESPACE=team-b --dry-run --mode app",
    "--dry-run --mode controller+app",
    "--mode controller",
    "--dry-run --mode bogus",
    "NAMESPACE=controller --dry-run --mode app",
    "uninstall --mode controller",
]

_CONTROLLER = {"name": "mlrun-ce-controller", "namespace": "controller", "chart": "mlrun-ce-0.12.0"}
_APP = {"name": "mlrun-ce", "namespace": "team-a", "chart": "mlrun-ce-0.12.0"}
_MODES = json.dumps({"mlrun-ce-controller": "controller", "mlrun-ce": "app"})
# Cluster state for the multi-namespace cases, too structured for a KEY=VALUE token.
MODE_ENV = {
    # A controller is installed.
    "--dry-run --mode app": {
        "STUB_CRDS_EXIST": "1",
        "STUB_HELM_LIST": json.dumps([_CONTROLLER]),
        "STUB_RELEASE_MODES": _MODES,
    },
    # The controller is somewhere else than --controller-namespace says.
    "--dry-run --mode app --controller-namespace platform": {
        "STUB_CRDS_EXIST": "1",
        "STUB_HELM_LIST": json.dumps([_CONTROLLER]),
        "STUB_RELEASE_MODES": _MODES,
    },
    # A second app namespace: team-a holds the default NodePorts, so team-b's move.
    "NAMESPACE=team-b --dry-run --mode app": {
        "STUB_CRDS_EXIST": "1",
        "STUB_HELM_LIST": json.dumps([_CONTROLLER, {**_APP, "name": "mlrun-ce-a"}]),
        "STUB_RELEASE_MODES": json.dumps(
            {"mlrun-ce-controller": "controller", "mlrun-ce-a": "app"}
        ),
        "STUB_NODEPORTS": (
            "team-a/mlrun-jupyter/mlrun-ce-a 30040\nteam-a/mlrun-ui/mlrun-ce-a 30060\n"
        ),
    },
    # An upgrade of the controller: its crds/ are applied before helm.
    "--mode controller": {
        "STUB_RELEASE_EXISTS": "1",
        "STUB_CRDS_EXIST": "1",
        "STUB_HELM_LIST": json.dumps([_CONTROLLER]),
        "STUB_RELEASE_MODES": _MODES,
    },
    # App releases still use the controller.
    "uninstall --mode controller": {
        "STUB_HELM_LIST": json.dumps([_CONTROLLER, _APP]),
        "STUB_RELEASE_MODES": _MODES,
    },
}


def slugify(args):
    if not args:
        return "no-args"
    # Fixture paths would otherwise turn into unreadable filenames carrying a directory and
    # an extension; the basename identifies the case perfectly well.
    slug = args.replace("tests/installer/fixtures/", "").replace(".yaml", "")
    slug = slug.replace("--", "").replace(" ", "-").replace("/", "_").replace("=", "-")
    return re.sub(r"-{2,}", "-", slug).strip("-").lower()


def split_case(args):
    """(env, argv): leading KEY=VALUE tokens are the case's environment, the rest argv."""
    tokens = args.split()
    env = {}
    while tokens and re.fullmatch(r"[A-Z_]+=\S*", tokens[0]):
        key, _, value = tokens.pop(0).partition("=")
        env[key] = value
    return env, tokens


def run_case(args, tmp_path):
    """Run the installer with stubs on PATH; return (exit code, recorded calls)."""
    case_env, argv = split_case(args)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    STUB.chmod(0o755)
    for name in ("helm", "kubectl", "docker", "minikube"):
        (bin_dir / name).symlink_to(STUB)

    log = tmp_path / "calls.log"
    log.write_text("")

    # STUB_* are the stub's answer knobs, so one left exported in the caller's shell (say
    # STUB_HELM_EXIT=1) would change what every case records and make a local re-record
    # disagree with CI. Each case sets the ones it needs explicitly below.
    env = {key: value for key, value in os.environ.items() if not key.startswith("STUB_")}
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["STUB_LOG"] = str(log)
    env["STUB_CHART_DIR"] = str(Path(__file__).parent / "fixtures" / "chart")
    generated = tmp_path / "mlrun-ce-values.yaml"
    env["GENERATED_VALUES_FILE"] = str(generated)
    env["INSTALL_LOG_FILE"] = str(tmp_path / "mlrun-ce-install.log")
    # A complete non-interactive answer set, so the run never stops at a prompt and any
    # difference is about logic rather than about a question being asked.
    env.update(
        {
            "NON_INTERACTIVE": "true",
            "EXTERNAL_HOST_ADDRESS": "localhost",
            "REGISTRY_URL": "index.docker.io/someone",
            "REGISTRY_USERNAME": "someone",
            "REGISTRY_PASSWORD": "secret",
            "REGISTRY_EMAIL": "someone@example.com",
            "STUB_SC_STABLE": "true",
        }
    )
    for leaked in ("CI", "KUBE_CONTEXT", "CHART_PATH", "CE_VERSION", "CONFIG_FILE"):
        env.pop(leaked, None)

    # The uninstall cases exist to record what gets destroyed, so they need something to
    # destroy. With the stub's defaults there is no release and no volumes, and the dry-run
    # recording is then indistinguishable from the for-real one — which is exactly the bug
    # the pair was added to catch. The Bound PV is there to stay put in both.
    if args.startswith("uninstall"):
        env.update(
            {
                "STUB_RELEASE_EXISTS": "1",
                "STUB_HELM_LIST": json.dumps(
                    [{"name": "mlrun-ce", "namespace": "mlrun", "chart": "mlrun-ce-0.11.0"}]
                ),
                "STUB_PVCS": "data-mlrun-db-0\n",
                "STUB_PVS": "pv-released mlrun Released\npv-live mlrun Bound\n",
                "STUB_NUCLIO_FUNCTIONS": "nucliofunction.nuclio.io/demo-fn\n",
                "STUB_RUNTIME_WORKLOADS": "pod/demo-job-x7k2p\n",
                # name|helm.sh/chart|strimzi.io/cluster, as _STRIMZI_FIELDS prints them
                "STUB_KAFKAS": "kafka-stream|mlrun-ce-0.11.0|\n",
                "STUB_KAFKA_NODE_POOLS": "kafka-stream-pool|mlrun-ce-0.11.0|kafka-stream\n",
            }
        )

    # A config file supplies the registry identity itself, and a flag or env var always
    # beats the file, so leaving these set would mask the values the case exists to
    # exercise — the recording would look identical whether the file was read or not. The
    # password stays: it is deliberately never read from a config file.
    if "--config" in args:
        for supplied_by_config in (
            "REGISTRY_URL",
            "REGISTRY_USERNAME",
            "REGISTRY_EMAIL",
            "EXTERNAL_HOST_ADDRESS",
        ):
            env.pop(supplied_by_config, None)
    env.update(case_env)
    env.update(MODE_ENV.get(args, {}))

    # Invoked through the current interpreter rather than the shebang: pytest already has
    # the dependencies, so install.py's uv bootstrap is a no-op and the subprocess stays
    # cheap and offline.
    completed = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "install.py"), *argv],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=120,
    )
    calls = log.read_text()
    # The values the installer resolves now reach helm through this file, so its content
    # is as much part of the recording as the argv that names it.
    controller = generated.with_name("mlrun-ce-values-controller.yaml")
    calls = calls.replace(str(controller.resolve()), "<controller installer values>")
    calls = calls.replace(str(generated.resolve()), "<installer values>")
    calls = re.sub(r'[^"]*/mlrun-ce-chart-[^/"]+', "<pulled chart>", calls)
    if controller.exists():
        calls += "--- controller installer values ---\n" + controller.read_text()
    if generated.exists():
        calls += "--- installer values ---\n" + generated.read_text()
    return completed.returncode, calls


def render(exit_code, calls):
    return f"exit: {exit_code}\n---\n{calls}"


@pytest.mark.parametrize("args", CASES, ids=slugify)
def test_installer_makes_the_recorded_calls(args, tmp_path):
    exit_code, calls = run_case(args, tmp_path)
    actual = render(exit_code, calls)
    golden = GOLDEN_DIR / f"{slugify(args)}.txt"

    if os.environ.get("UPDATE_GOLDEN"):
        GOLDEN_DIR.mkdir(exist_ok=True)
        golden.write_text(actual)
        pytest.skip(f"recorded {golden.name}")

    assert golden.exists(), (
        f"no expectation recorded for `{args}` — run `make installer-test-golden-update`"
    )
    assert actual == golden.read_text(), (
        f"`install.py {args}` no longer does what golden/{golden.name} records.\n"
        f"If the change is intended, run `make installer-test-golden-update` and review "
        f"the diff."
    )
