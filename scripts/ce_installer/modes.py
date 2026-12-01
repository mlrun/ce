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
"""Multi-namespace installs: one controller release holding the chart's cluster-scoped
part, and an app release per namespace that uses it.

The chart ships a values file for each half (MODE_VALUES_FILES). This module picks it,
keeps the releases from colliding, checks the controller is there before an app goes in,
and keeps the controller's CRDs current, which helm does not do for a subchart's crds/.
"""

import atexit
import dataclasses
import json
import shutil
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Dict, List, Tuple

import yaml

from .console import cancel, die, log_info, log_warn
from .helm_ops import (
    COMPONENT_KEYS,
    _list_mlrun_ce_releases,
    _lookup,
    _values_file_contents,
    is_downgrade,
    merge_values,
)
from .settings import (
    CONTROLLER_RELEASE_NAME,
    DEFAULT_CONTROLLER_NAMESPACE,
    MODE_VALUES_FILES,
    MODES,
    Settings,
)
from .shell import helm, kubectl

# Written into every split release's values, so the next run can tell what it is.
MODE_MARKER = "installerMode"
FIELD_MANAGER = "mlrun-ce-installer"

# What an app release needs from the controller, by the --disable-* flag that drops it.
CONTROLLER_OBJECTS: Tuple[Tuple[str, str, str], ...] = (
    ("", "crd", "nucliofunctions.nuclio.io"),
    ("", "crd", "workflows.argoproj.io"),
    ("", "priorityclass", "workflow-controller"),
    ("disable_spark", "crd", "sparkapplications.sparkoperator.k8s.io"),
    ("disable_spark", "clusterrole", "spark-operator-controller"),
    ("disable_mpi", "crd", "mpijobs.kubeflow.org"),
    ("disable_mpi", "clusterrole", "mpi-operator"),
    ("disable_model_monitoring", "crd", "kafkas.kafka.strimzi.io"),
)
# The subcharts whose crds/ the controller release installs, by their values key.
CRD_SUBCHARTS = ("spark-operator", "strimzi-kafka-operator")


# --------------------------------------------------------------------------------------
# Resolving the mode
# --------------------------------------------------------------------------------------


def resolve_mode(settings: Settings) -> None:
    """Validate --mode and point a controller run at the controller namespace.

    NAMESPACE and RELEASE_NAME always name the app release; the controller's are
    --controller-namespace and CONTROLLER_RELEASE_NAME.
    """
    settings.mode = (settings.mode or "full").lower()
    if settings.mode not in MODES:
        raise die(
            f"Unknown mode '{settings.mode}' (from --mode, INSTALL_MODE or installer.mode); "
            f"expected one of: {', '.join(MODES)}."
        )
    settings.controller_namespace = settings.controller_namespace or DEFAULT_CONTROLLER_NAMESPACE
    if settings.mode == "full":
        return
    if settings.mode != "controller" and settings.namespace == settings.controller_namespace:
        raise die(
            f"NAMESPACE '{settings.namespace}' is the controller namespace. An app release "
            "goes in a namespace of its own: set NAMESPACE to another one."
        )
    if settings.mode == "controller":
        _point_at_controller(settings)
        if any(getattr(settings, attr) for attr in COMPONENT_KEYS):
            log_warn("The --disable-* flags apply to app releases; the controller ignores them.")
        if settings.local_registry or settings.enable_ingress:
            raise die(
                "--local-registry and --enable-ingress belong to an app install; the "
                "controller has no images to push and no UI to expose."
            )


def _point_at_controller(settings: Settings) -> None:
    settings.namespace = settings.controller_namespace
    settings.release_name = CONTROLLER_RELEASE_NAME
    generated = Path(settings.generated_values_file)
    settings.generated_values_file = str(
        generated.with_name(f"{generated.stem}-controller{generated.suffix}")
    )


def split_phases(settings: Settings) -> Tuple[Settings, Settings]:
    """controller+app as two runs: the controller's, then the app's.

    The -f file, the registry and the UI options are the app's; the controller gets none.
    """
    controller = dataclasses.replace(
        settings,
        mode="controller",
        values_file="",
        local_registry=False,
        enable_ingress=False,
        node_ports={},
        enabled_by_config=[],
        kept_installer_values={},
    )
    _point_at_controller(controller)
    app = dataclasses.replace(settings, mode="app", controller_in_this_run=True)
    return controller, app


def adopt_chart_source(app: Settings, controller: Settings) -> None:
    """The app phase installs the chart the controller phase resolved."""
    for attr in ("chart_ref", "ce_version", "ce_version_is_newest", "devel", "chart_path"):
        setattr(app, attr, getattr(controller, attr))


# --------------------------------------------------------------------------------------
# The mode's values file
# --------------------------------------------------------------------------------------

_PULLED: Dict[str, Path] = {}


def chart_dir(settings: Settings) -> Path:
    """The chart's files on disk: --chart-path, or the published chart pulled once."""
    if settings.chart_path:
        return Path(settings.chart_path)
    key = f"{settings.chart_ref}@{settings.ce_version}"
    if key not in _PULLED:
        target = Path(tempfile.mkdtemp(prefix="mlrun-ce-chart-"))
        atexit.register(shutil.rmtree, str(target), True)
        args = ["pull", settings.chart_ref, "--untar", "--untardir", str(target)]
        if settings.ce_version:
            args += ["--version", settings.ce_version]
        elif settings.devel:
            args.append("--devel")
        helm(settings, *args, check=True)
        _PULLED[key] = target / "mlrun-ce"
    return _PULLED[key]


def load_mode_values(settings: Settings) -> None:
    """Find the chart's values file for this mode and read it."""
    name = MODE_VALUES_FILES.get(settings.mode)
    if not name:
        return
    path = chart_dir(settings) / name
    if not path.is_file():
        raise die(
            f"The chart has no {name}, which --mode {settings.mode} installs with. It ships "
            "with mlrun-ce 0.11 and later: pick a newer --ce-version or --chart-path."
        )
    loaded = yaml.safe_load(path.read_text())
    settings.mode_values_file = str(path)
    settings.mode_values = loaded if isinstance(loaded, dict) else {}
    log_info(f"Mode '{settings.mode}': installing with the chart's {name}")


def merged_values(settings: Settings) -> dict:
    """The mode file with the -f file over it, as helm layers them."""
    return merge_values(settings.mode_values, _values_file_contents(settings))


def chart_version(settings: Settings) -> str:
    """The version this run installs: --ce-version, or a local chart's Chart.yaml."""
    if not settings.chart_path:
        return settings.ce_version
    try:
        chart = yaml.safe_load((Path(settings.chart_path) / "Chart.yaml").read_text())
    except (OSError, yaml.YAMLError):
        return ""
    return str((chart or {}).get("version", ""))


# --------------------------------------------------------------------------------------
# Releases already in the cluster
# --------------------------------------------------------------------------------------


def release_mode(settings: Settings, name: str, namespace: str) -> str:
    """full, controller or app, from the release's marker or the mode file's tell-tale keys."""
    result = helm(settings, "get", "values", name, "--namespace", namespace, "-o", "json")
    try:
        values = json.loads(result.out) if result.ok and result.out.strip() else {}
    except ValueError:
        values = {}
    values = values if isinstance(values, dict) else {}
    marked = values.get(MODE_MARKER)
    if marked in MODES:
        return str(marked)
    if _lookup(values, "mlrun.enabled") is False:
        return "controller"
    if _lookup(values, "nuclio.crd.create") is False:
        return "app"
    return "full"


def _releases(settings: Settings) -> List[Dict]:
    releases, error = _list_mlrun_ce_releases(settings, all_namespaces=True)
    if releases is not None:
        return releases
    log_warn(error)
    log_warn(f"  Checking only '{settings.namespace}' for MLRun CE releases.")
    releases, error = _list_mlrun_ce_releases(settings)
    if releases is None:
        raise die(error)
    return releases


def _chart_version_of(release: Dict) -> str:
    return str(release.get("chart", ""))[len("mlrun-ce-") :]


def refuse_conflicting_releases(settings: Settings) -> None:
    """The split-mode counterpart of refuse_a_second_release.

    One controller per cluster, at most one release per app namespace, no full release
    beside either, and app release names unique across namespaces: each app release owns
    a ClusterRole named after it.
    """
    for release in _releases(settings):
        name = str(release.get("name"))
        namespace = str(release.get("namespace") or settings.namespace)
        mode = release_mode(settings, name, namespace)
        where = f"{name} in '{namespace}' ({release.get('chart')})"

        if name == settings.release_name and namespace == settings.namespace:
            if mode != settings.mode:
                raise die(
                    f"Release {where} was installed as '{mode}', not '{settings.mode}'. "
                    "Changing the mode of a release is not supported: uninstall it first."
                )
            settings.installed_chart_version = _chart_version_of(release)
        elif mode == "full":
            raise die(
                f"MLRun CE is installed in one release, {where}, which holds the cluster-wide "
                "objects a controller would. Uninstall it before a split install."
            )
        elif mode == "controller":
            if settings.mode == "controller":
                raise die(f"The cluster already has a controller: {where}. One is enough.")
            if namespace != settings.controller_namespace:
                raise die(
                    f"The controller is {where}, not in '{settings.controller_namespace}'. "
                    f"Pass --controller-namespace {namespace}."
                )
            settings.controller_chart_version = _chart_version_of(release)
        elif settings.mode == "app" and namespace == settings.namespace:
            raise die(
                f"Namespace '{settings.namespace}' already has MLRun CE: {where}. Set "
                "RELEASE_NAME to it to upgrade it, or install into another namespace."
            )
        elif settings.mode == "app" and name == settings.release_name:
            raise die(
                f"Release name '{name}' is taken by {where}, and app releases share "
                "cluster-wide names. Set RELEASE_NAME to another name."
            )


def refuse_an_app_newer_than_its_controller(settings: Settings) -> None:
    """An app renders against the controller's CRDs, so it may not run a newer chart."""
    installed = settings.controller_chart_version
    target = chart_version(settings)
    if settings.controller_in_this_run or not installed or not is_downgrade(target, installed):
        return
    raise die(
        f"The controller runs chart {installed}; this app install is {target}, which is "
        "newer. Upgrade the controller first (--mode controller), then the apps."
    )


# --------------------------------------------------------------------------------------
# Preflight
# --------------------------------------------------------------------------------------


def _can_i(settings: Settings, verb: str, resource: str, namespace: str = "") -> bool:
    args = ["auth", "can-i", verb, resource]
    args += ["--namespace", namespace] if namespace else []
    return kubectl(settings, *args).out.strip() == "yes"


def _missing_rights(settings: Settings, needed: List[Tuple[str, str, str, str]]) -> List[str]:
    return [
        f"  - {verb} {resource}" + (f" in '{namespace}'" if namespace else "") + f": {why}"
        for verb, resource, namespace, why in needed
        if not _can_i(settings, verb, resource, namespace)
    ]


def controller_objects_missing(settings: Settings) -> List[str]:
    """`kind/name` for each object an app needs and the cluster does not have."""
    missing = []
    for flag, kind, name in CONTROLLER_OBJECTS:
        if flag and getattr(settings, flag):
            continue
        found = kubectl(settings, "get", kind, name, "-o", "name")
        if not found.ok and "forbidden" not in found.err.lower():
            missing.append(f"{kind}/{name}")
    return missing


def _otel_collector_on(settings: Settings) -> bool:
    if settings.otel_set_by_cli:
        return settings.enable_otel_collector
    return _lookup(merged_values(settings), "opentelemetry.collector.enabled") is True


def validate_mode(settings: Settings) -> bool:
    """The rights this mode needs, and for an app, the controller it needs."""
    if settings.mode == "controller":
        needed = [
            (verb, resource, "", "the controller's cluster-wide objects")
            for verb, resource in (
                ("create", "customresourcedefinitions"),
                ("create", "clusterroles"),
                ("create", "clusterrolebindings"),
                ("create", "mutatingwebhookconfigurations"),
                ("create", "priorityclasses"),
            )
        ]
        return _report_rights(settings, needed, "Ask a cluster admin to install the controller.")

    if settings.mode != "app":
        return True
    ok = True
    if not settings.controller_in_this_run:
        missing = controller_objects_missing(settings)
        if missing:
            log_warn(f"  No MLRun CE controller in this cluster: missing {', '.join(missing)}.")
            if _can_i(settings, "create", "customresourcedefinitions"):
                log_warn("  Install it in the same run with --mode controller+app.")
            else:
                log_warn("  Ask a cluster admin to run the installer with --mode controller.")
            ok = False
    needed = [("create", "deployments", settings.namespace, "the MLRun services")]
    if not settings.disable_model_monitoring:
        needed.append(
            (
                "create",
                "roles",
                settings.controller_namespace,
                "Kafka access to the operator (or --disable-model-monitoring)",
            )
        )
    if _otel_collector_on(settings):
        needed.append(
            ("create", "clusterroles", "", "the OpenTelemetry collector (or --enable-otel off)")
        )
    return _report_rights(settings, needed, "Ask for these rights, or turn the feature off.") and ok


def _report_rights(settings: Settings, needed: List, hint: str) -> bool:
    missing = _missing_rights(settings, needed)
    if not missing:
        log_info(f"  Permissions for --mode {settings.mode}: OK")
        return True
    log_warn(f"  --mode {settings.mode} needs rights this user does not have:")
    for line in missing:
        log_warn(line)
    log_warn(f"  {hint}")
    return False


# --------------------------------------------------------------------------------------
# Controller CRDs
# --------------------------------------------------------------------------------------


def _subchart_crds(chart: Path, subchart: str) -> List[Tuple[str, bytes]]:
    """(name, content) for each file in a vendored subchart's crds/, packed or unpacked."""
    found: List[Tuple[str, bytes]] = []
    for directory in (chart / "charts").glob(f"{subchart}*/crds"):
        found += [(p.name, p.read_bytes()) for p in sorted(directory.glob("*.yaml"))]
    for packed in sorted((chart / "charts").glob(f"{subchart}-*.tgz")):
        with tarfile.open(packed) as archive:
            for member in archive.getmembers():
                parts = Path(member.name).parts
                if member.isfile() and len(parts) == 3 and parts[1] == "crds":
                    handle = archive.extractfile(member)
                    if handle:
                        found.append((parts[2], handle.read()))
    return found


def reconcile_controller_crds(settings: Settings) -> None:
    """Apply the crds/ CRDs of the controller's subcharts on an upgrade.

    helm installs a subchart's crds/ once and never upgrades them, so after a chart bump
    the operators would run against the old schemas.
    """
    if settings.mode != "controller" or not settings.installed_chart_version:
        return
    values = merged_values(settings)
    chart = chart_dir(settings)
    applied: List[str] = []
    for subchart in CRD_SUBCHARTS:
        if _lookup(values, f"{subchart}.enabled") is False:
            continue
        for name, content in _subchart_crds(chart, subchart):
            if settings.dry_run:
                applied.append(name)
                continue
            kubectl(
                settings,
                "apply",
                "--server-side",
                "--force-conflicts",
                f"--field-manager={FIELD_MANAGER}",
                "-f",
                "-",
                input_data=content.decode(),
                check=True,
            )
            applied.append(name)
    if applied:
        verb = "Would update" if settings.dry_run else "Updated"
        log_info(f"{verb} the controller's CRDs, which helm does not upgrade: {', '.join(applied)}")


# --------------------------------------------------------------------------------------
# Uninstall
# --------------------------------------------------------------------------------------


def app_releases(settings: Settings) -> List[str]:
    """`name in 'namespace'` for every app release in the cluster."""
    return [
        f"{r.get('name')} in '{r.get('namespace')}'"
        for r in _releases(settings)
        if release_mode(settings, str(r.get("name")), str(r.get("namespace"))) == "app"
    ]


def refuse_an_unsafe_uninstall(settings: Settings) -> None:
    """Uninstalling the controller deletes the Nuclio and Argo CRDs, and with them every
    function and workflow in every app namespace. Ask by name, or refuse."""
    if settings.mode != "controller":
        return
    apps = app_releases(settings)
    if not apps or settings.dry_run:
        if apps:
            log_warn(f"A real run would refuse: app releases still use the controller: {apps}")
        return
    log_warn(f"App releases still use this controller: {', '.join(apps)}.")
    log_warn("  Removing it deletes its CRDs, and every Nuclio function and workflow in them.")
    if settings.non_interactive:
        raise die("Uninstall the app releases first (--mode app), then the controller.")
    typed = _ask(f"Type '{settings.controller_namespace}' to uninstall it anyway: ")
    if typed != settings.controller_namespace:
        raise cancel("Nothing on the cluster was changed.")


def _ask(question: str) -> str:
    sys.stderr.write(question)
    sys.stderr.flush()
    try:
        return input().strip()
    except EOFError:
        return ""


def controller_crds_present(settings: Settings) -> bool:
    return not controller_objects_missing(settings)
