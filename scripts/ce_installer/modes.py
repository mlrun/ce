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
# The value that turns each optional component of an app on.
COMPONENT_SWITCHES = {
    "disable_spark": "spark-operator.enabled",
    "disable_mpi": "mpi-operator.deployment.create",
    "disable_model_monitoring": "kafka.enabled",
}
# What templates/kafka/kafka-rbac.yaml's Role grants; its creator must hold it too.
KAFKA_ROLE_RIGHTS = (
    *((verb, "kafkatopics.kafka.strimzi.io")
      for verb in ("get", "list", "watch", "create", "update", "patch", "delete")),
    *((verb, resource)
      for resource in ("kafkatopics.kafka.strimzi.io/status", "kafkausers.kafka.strimzi.io",
                       "kafkas.kafka.strimzi.io")
      for verb in ("get", "list", "watch")),
)  # fmt: skip
# What the app's OpenTelemetry CR-installer hook waits for.
OTEL_CRDS = (
    "opentelemetrycollectors.opentelemetry.io",
    "instrumentations.opentelemetry.io",
    "opampbridges.opentelemetry.io",
)
# The subcharts whose crds/ the controller release installs, by their values key.
CRD_SUBCHARTS = ("spark-operator", "strimzi-kafka-operator")


# --------------------------------------------------------------------------------------
# Resolving the mode
# --------------------------------------------------------------------------------------


# Options that configure MLRun itself, which only an app release runs.
APP_ONLY_OPTIONS = (
    ("trigger_migrations", "--trigger-migrations"),
    ("mlrun_version", "MLRUN_VERSION"),
    ("nuclio_version", "NUCLIO_VERSION"),
)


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
    # app and controller+app: NAMESPACE is the app's.
    if settings.mode != "controller" and settings.namespace == settings.controller_namespace:
        raise die(
            f"NAMESPACE '{settings.namespace}' is the controller namespace. An app release "
            "goes in a namespace of its own: set NAMESPACE to another one."
        )
    if settings.mode == "controller":
        _point_at_controller(settings)
        if any(getattr(settings, attr) for attr in COMPONENT_KEYS):
            log_warn("The --disable-* flags apply to app releases; the controller ignores them.")
        app_only = [flag for attr, flag in APP_ONLY_OPTIONS if getattr(settings, attr)]
        if app_only:
            log_warn(f"{', '.join(app_only)} apply to app releases; the controller ignores them.")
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
    """full, controller or app, from the release's marker or the mode file's tell-tale keys;
    "" when its values can't be read."""
    result = helm(
        settings, "get", "values", name, "--namespace", namespace, "-o", "json", log_stdout=False
    )
    if not result.ok:
        return ""
    try:
        values = json.loads(result.out) if result.out.strip() else {}
    except ValueError:
        return ""
    values = values if isinstance(values, dict) else {}
    marked = values.get(MODE_MARKER)
    if marked in MODES:
        return str(marked)
    if _lookup(values, "mlrun.enabled") is False:
        return "controller"
    if _lookup(values, "nuclio.crd.create") is False:
        return "app"
    return "full"


def _releases(settings: Settings, strict: bool = False) -> Tuple[List[Dict], bool]:
    """The mlrun-ce releases, and whether they are the whole cluster's."""
    releases, error = _list_mlrun_ce_releases(settings, all_namespaces=True)
    if releases is not None:
        return releases, True
    if strict:
        raise die(f"{error}\n  The controller can't be checked against every app release.")
    log_warn(error)
    log_warn(f"  Checking only '{settings.namespace}' for MLRun CE releases.")
    releases, error = _list_mlrun_ce_releases(settings)
    if releases is None:
        raise die(error)
    return releases, False


def _chart_version_of(release: Dict) -> str:
    return str(release.get("chart", ""))[len("mlrun-ce-") :]


def refuse_conflicting_releases(settings: Settings) -> None:
    """The split-mode counterpart of refuse_a_second_release.

    One controller per cluster, at most one release per app namespace, no full release
    beside either, and app release names unique across namespaces: each app release owns
    a ClusterRole named after it.
    """
    # A controller must see every app; an app user may only see their own namespace.
    releases, whole_cluster = _releases(settings, strict=settings.mode == "controller")
    for release in releases:
        name = str(release.get("name"))
        namespace = str(release.get("namespace") or settings.namespace)
        mode = release_mode(settings, name, namespace)
        where = f"{name} in '{namespace}' ({release.get('chart')})"
        if not mode:
            raise die(f"Can't read the values of {where}, so its mode is unknown.")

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
        elif settings.mode == "controller" and namespace == settings.namespace:
            raise die(
                f"Namespace '{namespace}' already has an app release: {where}. Pick another "
                "--controller-namespace for the controller."
            )
        elif settings.mode == "controller":
            version, newest = _chart_version_of(release), settings.newest_app_chart_version
            if not newest or is_downgrade(version, newest):
                settings.newest_app_chart_version = version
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
    if settings.mode == "app" and not whole_cluster and not settings.controller_in_this_run:
        _read_controller_version(settings)


def _read_controller_version(settings: Settings) -> None:
    """Without a cluster-wide list, look for the controller in its own namespace."""
    there = dataclasses.replace(settings, namespace=settings.controller_namespace)
    releases, _ = _list_mlrun_ce_releases(there)
    for release in releases or []:
        if release.get("name") == CONTROLLER_RELEASE_NAME:
            settings.controller_chart_version = _chart_version_of(release)
            return
    if releases is None:
        log_warn(
            f"  Can't list the releases in '{settings.controller_namespace}', so the "
            "controller's chart version is unchecked. It must be this chart's version or newer."
        )


def refuse_a_mode_mismatch(settings: Settings) -> None:
    """Another mode on a release would bypass its own mode's safeguards."""
    installed = release_mode(settings, settings.release_name, settings.namespace)
    if installed == (settings.mode or "full"):
        return
    if not installed:
        if not helm(
            settings, "status", settings.release_name, "--namespace", settings.namespace
        ).ok:
            return
        raise die(
            f"Can't read the values of release {settings.release_name} in "
            f"'{settings.namespace}', so its mode is unknown."
        )
    raise die(
        f"Release {settings.release_name} in '{settings.namespace}' was installed as "
        f"'{installed}'. Run the installer with --mode {installed}."
    )


def refuse_an_app_newer_than_its_controller(settings: Settings) -> None:
    """An app renders against the controller's CRDs, so it may not run a newer chart."""
    if settings.mode == "controller":
        _refuse_a_controller_older_than_its_apps(settings)
        return
    installed = settings.controller_chart_version
    target = chart_version(settings)
    if settings.controller_in_this_run or not installed or not is_downgrade(target, installed):
        return
    raise die(
        f"The controller runs chart {installed}; this app install is {target}, which is "
        "newer. Upgrade the controller first (--mode controller), then the apps."
    )


def _refuse_a_controller_older_than_its_apps(settings: Settings) -> None:
    newest, target = settings.newest_app_chart_version, chart_version(settings)
    if not newest or not is_downgrade(newest, target):
        return
    raise die(
        f"An app release runs chart {newest}; this controller install is {target}, which is "
        "older and would replace the CRDs that app uses. Downgrade the apps first."
    )


# --------------------------------------------------------------------------------------
# Preflight
# --------------------------------------------------------------------------------------


def _can_i(settings: Settings, verb: str, resource: str, namespace: str = "") -> bool:
    # can-i reads TYPE/NAME as a named object; a subresource goes in its own flag.
    resource, _, subresource = resource.partition("/")
    args = ["auth", "can-i", verb, resource]
    args += ["--subresource", subresource] if subresource else []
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
    missing, unreadable = [], []
    objects = [(kind, name) for flag, kind, name in CONTROLLER_OBJECTS
               if not (flag and _component_off(settings, flag))]  # fmt: skip
    if _otel_collector_on(settings):
        objects += [("crd", name) for name in OTEL_CRDS]
    for kind, name in objects:
        found = kubectl(settings, "get", kind, name, "-o", "name")
        if found.ok:
            continue
        # A namespace-only user can't read cluster-scoped objects; that isn't "missing".
        if "forbidden" in found.err.lower():
            unreadable.append(f"{kind}/{name}")
        else:
            missing.append(f"{kind}/{name}")
    if unreadable:
        log_warn(f"  Can't read {', '.join(unreadable)}, so the controller check was skipped.")
        log_warn("  If the controller isn't installed, the app install will fail.")
    return missing


def _component_off(settings: Settings, flag: str) -> bool:
    """Off by its --disable-* flag, or by the values when no flag or config decides."""
    if getattr(settings, flag):
        return True
    if flag in settings.enabled_by_config:
        return False
    return _lookup(merged_values(settings), COMPONENT_SWITCHES[flag]) is False


def _otel_collector_on(settings: Settings) -> bool:
    # Set by a flag, the config or ENABLE_OTEL_COLLECTOR, it is written over -f.
    if settings.otel_set_by_cli or settings.enable_otel_collector:
        return settings.enable_otel_collector
    return _lookup(merged_values(settings), "opentelemetry.collector.enabled") is True


def _kafka_rbac_on(settings: Settings) -> bool:
    if settings.disable_model_monitoring:
        return False
    if "disable_model_monitoring" in settings.enabled_by_config:
        return True
    return _lookup(merged_values(settings), "kafka.rbac.enabled") is not False


def refuse_a_collector_without_its_operator(controller: Settings, app: Settings) -> None:
    """controller+app: the app's collector hook waits for CRDs only the operator installs."""
    operator_off = controller.otel_set_by_cli and not controller.enable_otel_operator
    if operator_off and _otel_collector_on(app):
        raise die(
            "The OpenTelemetry collector needs the operator, which this run turns off on the "
            "controller. Add --enable-otel-operator, or turn the collector off."
        )


def warn_about_controller_owned_options(settings: Settings) -> None:
    """Name the options an app release ignores because the controller owns them."""
    if settings.mode != "app":
        return
    ignored = []
    if settings.enable_otel_operator:
        ignored.append("the OpenTelemetry operator")
    if "disable_system_monitoring" in settings.enabled_by_config:
        ignored.append("system monitoring (Prometheus and Grafana)")
    if ignored:
        log_warn(f"  An app release leaves {' and '.join(ignored)} to the controller: ignored.")


def validate_mode(settings: Settings) -> bool:
    """The rights this mode needs, and for an app, the controller it needs."""
    if settings.mode == "controller":
        needed = [
            (verb, resource, "", "the controller's cluster-wide objects")
            for verb, resource in (
                ("create", "customresourcedefinitions"),
                # The installer applies the CRDs server-side, which is a patch.
                ("patch", "customresourcedefinitions"),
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
    if _kafka_rbac_on(settings):
        why = "Kafka access to the operator (or --disable-model-monitoring)"
        needed += [
            ("create", resource, settings.controller_namespace, why)
            for resource in ("roles", "rolebindings")
        ]
        # escalate covers creating the Role, bind its RoleBinding; without both, hold its rules.
        if not all(
            _can_i(settings, verb, "roles", settings.controller_namespace)
            for verb in ("escalate", "bind")
        ):
            needed += [
                (verb, resource, settings.controller_namespace, f"the Kafka Role grants it; {why}")
                for verb, resource in KAFKA_ROLE_RIGHTS
            ]
    if _otel_collector_on(settings):
        why = "the OpenTelemetry collector (or --enable-otel off)"
        # A role may grant only what its creator holds: the collector's ClusterRole rules.
        needed += [
            (verb, resource, "", why)
            for verb, resource in (
                ("create", "clusterroles"),
                ("create", "clusterrolebindings"),
                ("get", "customresourcedefinitions"),
                ("list", "customresourcedefinitions"),
                ("get", "namespaces"),
                ("patch", "namespaces"),
                ("update", "namespaces"),
            )
        ]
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
    """Apply the crds/ CRDs of the controller's subcharts, on install and upgrade alike.

    helm never upgrades crds/, and installing them beside our server-side apply makes two
    owners that conflict on the next install; so the controller runs helm with --skip-crds.
    """
    if settings.mode != "controller":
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
        verb = "Would apply" if settings.dry_run else "Applied"
        log_info(f"{verb} the controller's CRDs: {', '.join(applied)}")


# --------------------------------------------------------------------------------------
# Uninstall
# --------------------------------------------------------------------------------------


def app_releases(settings: Settings) -> List[str]:
    """`name in 'namespace'` for every app release in the cluster."""
    apps = []
    for release in _releases(settings, strict=True)[0]:
        name, namespace = str(release.get("name")), str(release.get("namespace"))
        mode = release_mode(settings, name, namespace)
        if not mode:
            raise die(f"Can't read the values of {name} in '{namespace}': is it an app?")
        if mode == "app":
            apps.append(f"{name} in '{namespace}'")
    return apps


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
