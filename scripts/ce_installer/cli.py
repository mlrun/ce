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
"""Turning a command line into a run: the argv pre-parse click cannot express, the typer
command, the run order, and the entry point."""

import platform
import re
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import List, Optional, Sequence

import click
import typer
import typer.rich_utils

from .cluster import (
    ensure_namespace,
    gather_install_params,
    resolve_chart_source,
    resolve_external_host,
    validate_chart_path,
)
from .config import check_chart_source, check_required_non_interactive, load_config
from .console import (
    LOG_LEVELS,
    Cancelled,
    InstallerError,
    close_debug_log,
    debug_log_path,
    die,
    err,
    log_debug,
    log_info,
    log_warn,
    open_debug_log,
    out,
    set_log_level,
)
from .helm_ops import (
    do_uninstall,
    helm_install,
    refuse_a_second_release,
    refuse_an_unasked_downgrade,
    refuse_values_file_collision,
    settle_existing_installer_values,
    write_installer_values,
)
from .modes import (
    adopt_chart_source,
    controller_crds_present,
    load_mode_values,
    reconcile_controller_crds,
    refuse_a_collector_without_its_operator,
    refuse_a_mode_mismatch,
    refuse_an_app_newer_than_its_controller,
    refuse_an_unsafe_uninstall,
    refuse_conflicting_releases,
    resolve_mode,
    split_phases,
    validate_mode,
    warn_about_controller_owned_options,
)
from .registry import (
    apply_registry_secret,
    deploy_local_registry,
    prepare_local_registry,
    prepare_registry_secret,
)
from .release_values import load_previous_values, report_value_changes
from .settings import (
    COMMANDS,
    DEFAULT_INGRESS_CLASS,
    UNKNOWN_VERSION,
    Settings,
    apply_version_floors,
    env_str,
    env_true,
    registry_password_from_env,
)
from .shell import check_requirements, redact
from .ui import confirm_target
from .validators import run_blocking_validators, run_validators

# --------------------------------------------------------------------------------------
# Version
# --------------------------------------------------------------------------------------

try:
    from ._chart_version import CHART_VERSION as BUILT_IN_CHART_VERSION
except ImportError:
    # Written into the wheel by scripts/hatch_build.py, so it is absent in a checkout —
    # where the chart itself is present and authoritative anyway.
    BUILT_IN_CHART_VERSION = ""


def installer_version() -> str:
    """Report the chart version, whether or not a chart is sitting next to this file.

    The installer has no version of its own — it ships with the chart and is released by
    the same tag — so there is exactly one number, in charts/mlrun-ce/Chart.yaml. It is
    reached two ways, in this order:

    1. The chart in the surrounding checkout, which is authoritative and always current. A
       developer editing Chart.yaml sees the new value immediately, with nothing to rebuild.
    2. A value baked in at build time by hatch_build.py, for an installed copy that has no
       checkout around it — `uvx --from "git+...#subdirectory=scripts"` and friends.

    Only a copy that is neither in a checkout nor built by that pipeline is genuinely
    unknown, and then nothing records which commit it came from; pin by release tag.

    Path.resolve() follows symlink chains in one step; `make installer-link` puts the
    command on PATH as a link into a checkout, and the link's own directory has no chart.
    """
    try:
        package_dir = Path(__file__).resolve().parent
    except OSError:
        package_dir = None

    if package_dir is not None:
        # scripts/ce_installer/cli.py -> scripts/ -> repo root -> charts/mlrun-ce
        chart_yaml = package_dir.parent.parent / "charts" / "mlrun-ce" / "Chart.yaml"
        if chart_yaml.is_file():
            match = re.search(r"^version:\s*(\S+)", chart_yaml.read_text(), re.MULTILINE)
            if match:
                return match.group(1)

    return BUILT_IN_CHART_VERSION or UNKNOWN_VERSION


def print_version() -> None:
    out.print(f"mlrun-ce installer {installer_version()}")


# --------------------------------------------------------------------------------------
# argv pre-parse
#
# Three things the bash installer's hand-rolled parse_args does that click does not do
# natively, handled here so the command itself can stay a plain typer command:
#
# 1. --enable-ingress [CLASS] and --enable-otel [MODE] take an *optional* value, consumed
#    only when the next token is not itself an option.
# 2. The otel flags are order-sensitive: a mode names a complete state, so
#    `--enable-otel collector --enable-otel-instrumentation` ends with instrumentation on
#    while the reverse order does not. click does not preserve inter-option order.
#
# A value is "another option" if it starts with a single dash, not two. bash tested
# `!= --*`, which let `--enable-ingress -f values.yaml` read "-f" as the ingress class and
# strand the path; no ingress class, otel mode, version or path legitimately begins with a
# dash, so the stricter test costs nothing and closes that.
# --------------------------------------------------------------------------------------

OTEL_GRANULAR = (
    "--enable-otel-operator",
    "--enable-otel-collector",
    "--enable-otel-namespace-label",
    "--enable-otel-instrumentation",
)

# Options that require a value and reject a following "--flag", matching the bash
# `if [[ -z "${2:-}" || "${2:-}" == --* ]]` guards.
VALUE_REQUIRED = {
    "--chart-path": "Option {opt} requires a directory path (e.g. --chart-path ./charts/mlrun-ce).",
    "--ce-version": "Option {opt} requires a version value (e.g. --ce-version 0.11.0).",
    "--config": "Option {opt} requires a file path (e.g. --config ce-config.yaml).",
    "--kube-context": "Option {opt} requires a context name (e.g. --kube-context kind-ce).",
    "--log-level": "Option {opt} requires a level: info or warning.",
    "--mode": "Option {opt} requires a mode: full, controller, app or controller+app.",
    "--controller-namespace": "Option {opt} requires a namespace name.",
}


def inject_default_command(args: Sequence[str]) -> List[str]:
    """Pull an optional leading verb off the front, defaulting to `install`.

    Kept in front of the flag parser so that stays a pure flag parser. No verb (or a
    leading flag) means install, which is what every invocation predating commands relied
    on; an unrecognised bare word is an error rather than an install, so a typo like
    `unistall` cannot wipe a cluster's worth of PVCs.
    """
    args = list(args)
    if not args:
        return ["install"]

    first = args[0]
    if first in COMMANDS:
        return args
    if first.startswith("-"):
        return ["install", *args]
    raise die(
        f"Unknown command '{first}'. Expected one of: install, uninstall, version, help.\n"
        "[INFO] Flags may be passed without a command, e.g. '--dry-run' is the same as "
        "'install --dry-run'."
    )


def otel_flags_present(args: Sequence[str]) -> bool:
    """Whether the CLI said anything about otel at all.

    Distinct from the resolved state, which cannot answer this: `--enable-otel off` and
    passing no flag both leave the four booleans False, and only the first of those means
    the user has decided. load_config needs to tell them apart.
    """
    return any(
        token == "--enable-otel" or token.startswith("--enable-otel=") or token in OTEL_GRANULAR
        for token in args
    )


def resolve_otel_flags(args: Sequence[str], start: Sequence[bool]) -> List[bool]:
    """Fold the otel flags left-to-right into a final (operator, collector, label, instr) state.

    Order is significant and deliberate: a MODE names a *complete* state, so `collector`
    has to mean "no auto-instrumentation" even when the env vars or an earlier granular
    flag turned those two on.
    """
    state = list(start)

    def apply_mode(mode: str) -> None:
        if mode == "off":
            state[:] = [False, False, False, False]
        elif mode == "collector":
            # Set, not just left alone: see the docstring.
            state[:] = [True, True, False, False]
        elif mode == "full":
            state[:] = [True, True, True, True]
        else:
            raise die(f"Invalid --enable-otel mode: '{mode}' (expected off, collector, or full).")

    index = 0
    while index < len(args):
        token = args[index]
        if token == "--enable-otel":
            mode = "full"
            if index + 1 < len(args) and not args[index + 1].startswith("-"):
                mode = args[index + 1]
                index += 1
            apply_mode(mode)
        elif token.startswith("--enable-otel="):
            apply_mode(token.split("=", 1)[1] or "full")
        elif token in OTEL_GRANULAR:
            state[OTEL_GRANULAR.index(token)] = True
        index += 1

    return state


def normalize_argv(args: Sequence[str]) -> List[str]:
    """Rewrite optional-value flags into explicit `--flag=value` form for click.

    Also enforces the bash "this option requires a value" guards, which click would
    otherwise satisfy by swallowing the following flag as the value.
    """
    result: List[str] = []
    index = 0
    while index < len(args):
        token = args[index]
        nxt = args[index + 1] if index + 1 < len(args) else None

        if token in ("--enable-ingress", "--enable-otel"):
            if nxt is not None and not nxt.startswith("-"):
                result.append(f"{token}={nxt}")
                index += 2
                continue
            # Bare. An empty value means "flag given, no explicit value"; --enable-otel's
            # own default of "full" is applied by resolve_otel_flags, which reads raw argv.
            result.append("{}={}".format(token, "full" if token == "--enable-otel" else ""))
            index += 1
            continue

        if token in VALUE_REQUIRED:
            if nxt is None or nxt.startswith("-"):
                raise die(VALUE_REQUIRED[token].format(opt=token))
            result.extend([token, nxt])
            index += 2
            continue

        if token in ("-f", "--values"):
            if nxt is None or nxt == "" or nxt.startswith("-"):
                raise die(f"Option {token} requires a value (path to YAML file).")
            result.extend([token, nxt])
            index += 2
            continue

        result.append(token)
        index += 1

    return result


# --------------------------------------------------------------------------------------
# Run order
# --------------------------------------------------------------------------------------


def execute(settings: Settings) -> None:
    # First, for install and uninstall alike: without helm, kubectl and a reachable cluster
    # nothing below can do anything, and every later failure would only be a symptom.
    check_requirements(settings)
    if settings.dry_run and debug_log_path():
        log_info(
            "Dry run: nothing on the cluster changes. Every command and its output, the "
            f"rendered manifests included, go to the debug log: {debug_log_path()}"
        )

    if settings.hard_clean and not settings.uninstall:
        raise die("--hard-clean requires --uninstall.")
    if settings.delete_namespace and not settings.hard_clean:
        raise die("--delete-namespace requires --hard-clean.")

    resolve_mode(settings)
    if settings.mode == "controller+app":
        execute_both(*split_phases(settings))
        return

    if settings.uninstall:
        uninstall(settings)
        return

    write_secret = prepare(settings)
    confirm_target(settings)
    apply(settings, write_secret)


def execute_both(controller: Settings, app: Settings) -> None:
    """controller+app: the app goes in after the controller and comes out before it.

    Both phases read and ask before either writes, so a refusal in the app phase leaves
    the cluster as it was.
    """
    if app.uninstall:
        uninstall(app)
        uninstall(controller)
        return
    # The controller phase writes its files first, so the app's -f must not be one of them.
    refuse_values_file_collision(app, controller)
    controller_secret = prepare(controller)
    adopt_chart_source(app, controller)
    app_secret = prepare(app)
    refuse_a_collector_without_its_operator(controller, app)
    confirm_target(controller)
    confirm_target(app)
    apply(controller, controller_secret)
    if app.dry_run and not controller_crds_present(app):
        # A server dry run maps every object to a CRD the controller has not installed yet.
        write_installer_values(app)
        log_warn("Dry run: the app phase renders only once the controller's CRDs exist.")
        return
    apply(app, app_secret)


def uninstall(settings: Settings) -> None:
    if settings.mode == "app" and settings.namespace == settings.controller_namespace:
        raise die("--mode app uninstalls an app release; this is the controller namespace.")
    refuse_a_mode_mismatch(settings)
    refuse_an_unsafe_uninstall(settings)
    do_uninstall(settings)


def refuse_colliding_releases(settings: Settings) -> None:
    if settings.mode not in ("", "full"):
        refuse_conflicting_releases(settings)
        return
    refuse_a_second_release(settings)
    if settings.installed_chart_version:
        refuse_a_mode_mismatch(settings)


def prepare(settings: Settings) -> bool:
    """Everything before the first write: checks, prompts, the values. Returns whether the
    registry secret is to be written."""
    controller = settings.mode == "controller"
    # After the uninstall branch, so tearing a release down does not demand registry
    # credentials, and outside load_config, so an env-var-only --non-interactive run is
    # checked too.
    if not controller:
        check_required_non_interactive(settings)

    # The run is split at confirm_target: everything above it only reads and asks, so a
    # mistake caught there — a mistyped -f, an unpublished chart, a prompt answered with
    # Ctrl-C, a "no" to the summary — leaves the cluster exactly as it was. Everything
    # below it writes.
    if settings.values_file and not Path(settings.values_file).is_file():
        raise die(f"Values file not found: {settings.values_file}")
    refuse_values_file_collision(settings)
    validate_chart_path(settings)

    # Not a validator: --skip-validators must not wave through a release that collides.
    refuse_colliding_releases(settings)
    if not settings.skip_validators:
        run_blocking_validators(settings)
    if not settings.chart_ref:
        resolve_chart_source(settings)
    refuse_an_unasked_downgrade(settings)
    if settings.mode in ("controller", "app"):
        load_mode_values(settings)
        warn_about_controller_owned_options(settings)
        refuse_an_app_newer_than_its_controller(settings)
        if not settings.skip_validators and not validate_mode(settings):
            raise die(
                f"--mode {settings.mode} cannot go ahead (see above). Bypass with "
                "--skip-validators if you must proceed anyway."
            )

    if settings.local_registry or settings.enable_ingress:
        resolve_external_host(settings)
    if settings.local_registry:
        prepare_local_registry(settings)

    # Pure -f-only mode (no --config) stays fully self-contained: no secret creation, no
    # registry/host resolution — the values file must already reference an existing secret.
    # -f combined with --config runs the same secret creation / registry resolution as
    # --config-only, so the config-resolved fields have something to layer their --set on.
    write_secret = False
    if controller:
        pass
    elif settings.values_file and not settings.config_file:
        log_info(
            f"Using values file: {settings.values_file} "
            "(skipping secret creation and install prompts)"
        )
        # --local-registry names the registry, so it wins over the file's: otherwise the
        # registry is deployed, nothing uses it, and the builder talks plain HTTP to the
        # file's registry instead.
        if settings.local_registry:
            settings.registry_url = settings.local_registry_url
            write_secret = prepare_registry_secret(settings)
    else:
        write_secret = prepare_registry_secret(settings)
        gather_install_params(settings)

    load_previous_values(settings)
    if settings.trigger_migrations and settings.previous_values is None:
        log_warn("MLRun DB migrations were requested, but there is no release to upgrade; ignored.")
        settings.trigger_migrations = False
    if settings.skip_validators:
        log_info("Skipping pre-install validators (--skip-validators or SKIP_VALIDATORS)")
        log_warn("  NodePorts are not checked: one already taken fails the install.")
    else:
        run_validators(settings)
    # Before the change report, which has to see the keys a merge keeps.
    settle_existing_installer_values(settings)
    report_value_changes(settings)
    return write_secret


def apply(settings: Settings, write_secret: bool) -> None:
    ensure_namespace(settings)
    if settings.local_registry:
        deploy_local_registry(settings)
    if write_secret:
        apply_registry_secret(settings)
    # Before helm, so the upgraded operators start against their new schemas.
    reconcile_controller_crds(settings)
    helm_install(settings)


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------

# Raw argv, captured before click consumes it. resolve_otel_flags needs the original
# left-to-right order, which click does not preserve.
_RAW_ARGS: List[str] = []


# One colour for every option, switch, metavar and the usage line, legible on a light
# terminal as on a dark one. typer 0.29 renamed STYLE_METAVAR to STYLE_TYPES.
HELP_STYLE = "bold dark_cyan"
for _style in (
    "STYLE_OPTION",
    "STYLE_SWITCH",
    "STYLE_NEGATIVE_OPTION",
    "STYLE_NEGATIVE_SWITCH",
    "STYLE_METAVAR",
    "STYLE_TYPES",
    "STYLE_USAGE",
):
    if hasattr(typer.rich_utils, _style):
        setattr(typer.rich_utils, _style, HELP_STYLE)

app = typer.Typer(
    add_completion=False,
    context_settings={
        "help_option_names": ["-h", "--help"],
        # Unknown options are rejected
        "max_content_width": 100,
    },
)


@app.command(
    help=(
        "Interactive installer for MLRun CE on your local Kubernetes cluster. "
        "Creates a Docker registry secret (unless skipped) and installs the Helm chart "
        "with your local URL and registry URL, or from a values file.\n\n"
        "Commands: install (the default), uninstall, version, help. Flags may be passed "
        "with no command at all."
    )
)
def install(
    version: bool = typer.Option(
        False,
        "-v",
        "--version",
        help="Print the installer version (read from the chart it ships with)",
    ),
    uninstall: bool = typer.Option(
        False,
        "--uninstall",
        help="Uninstall the MLRun CE Helm release (uses RELEASE_NAME and NAMESPACE)",
    ),
    hard_clean: bool = typer.Option(
        False,
        "--hard-clean",
        help="Use with --uninstall: also delete all PVCs and PVs in the namespace (data loss!), "
        "and the Nuclio functions and MLRun runs in it (asked first when interactive)",
    ),
    delete_namespace: bool = typer.Option(
        False,
        "--delete-namespace",
        help="Use with --hard-clean: also delete the namespace and everything left in it, "
        "without asking (interactive runs ask; non-interactive ones keep it)",
    ),
    skip_secret: bool = typer.Option(
        False,
        "--skip-secret",
        help="Do not create or replace the registry secret (use existing one)",
    ),
    skip_validators: bool = typer.Option(
        False,
        "--skip-validators",
        help="Skip the pre-install validators (K8s/Helm version, StorageClass, registry auth, "
        "NodePort conflicts, node capacity)",
    ),
    values: Optional[str] = typer.Option(
        None,
        "-f",
        "--values",
        metavar="FILE",
        help="Use this YAML values file as the base for installation. Alone (no --config): "
        "fully self-contained (global.registry.*, versions, everything) — skips secret "
        "creation and prompts. Combined with --config: --config still creates the registry "
        "secret, and the values it resolves win over the same keys in this file.",
    ),
    show_progress: bool = typer.Option(
        False,
        "--show-progress",
        help="Show a live-updating UI with each deployment/statefulset progress during install",
    ),
    log_level: Optional[str] = typer.Option(
        None,
        "--log-level",
        metavar="LEVEL",
        help="info (the default) or warning: only warnings, errors, prompts and the result "
        "reach the terminal; the debug log still has everything",
    ),
    disable_system_monitoring: bool = typer.Option(
        False, "--disable-system-monitoring", help="Disable Grafana/Prometheus stack"
    ),
    disable_spark: bool = typer.Option(False, "--disable-spark", help="Disable Spark operator"),
    disable_mpi: bool = typer.Option(False, "--disable-mpi", help="Disable MPI operator resources"),
    disable_model_monitoring: bool = typer.Option(
        False, "--disable-model-monitoring", help="Disable Kafka + TimescaleDB components"
    ),
    enable_ingress: Optional[str] = typer.Option(
        None,
        "--enable-ingress",
        metavar="[CLASS]",
        help="Enable the chart's Ingress resources for UI/API/Jupyter/Nuclio (class defaults to "
        '"nginx"). Requires an ingress controller already present in the cluster — this '
        "installer does not install one for you.",
    ),
    # The five otel parameters are never read: their order decides the outcome and click
    # does not keep it, so resolve_otel_flags reads raw argv. Declared so click accepts the
    # flags and lists them in --help.
    enable_otel: Optional[str] = typer.Option(
        None,
        "--enable-otel",
        metavar="[MODE]",
        help="Convenience for the 4 granular toggles below. MODE is one of: off, collector "
        "(operator+collector only — metrics pipeline, no auto-instrumentation), or full (all 4). "
        "Bare --enable-otel means full. The granular flags still work individually and combine "
        "with this, left to right.",
    ),
    enable_otel_operator: bool = typer.Option(
        False,
        "--enable-otel-operator",
        help="--set opentelemetry-operator.enabled=true (installs CRDs/webhook/manager)",
    ),
    enable_otel_collector: bool = typer.Option(
        False,
        "--enable-otel-collector",
        help="--set opentelemetry.collector.enabled=true (deploys the Collector -> Prometheus)",
    ),
    enable_otel_namespace_label: bool = typer.Option(
        False,
        "--enable-otel-namespace-label",
        help="--set opentelemetry.namespaceLabel.enabled=true (labels NAMESPACE; auto-instruments "
        "every Python pod in it once the operator+instrumentation are also on)",
    ),
    enable_otel_instrumentation: bool = typer.Option(
        False,
        "--enable-otel-instrumentation",
        help="--set opentelemetry.instrumentation.enabled=true (creates the Instrumentation CR)",
    ),
    local_registry: bool = typer.Option(
        False, "--local-registry", help="Deploy a local registry:2 registry inside the cluster"
    ),
    mode: Optional[str] = typer.Option(
        None,
        "--mode",
        metavar="MODE",
        help="full (the default): everything in one release. controller: only the "
        "cluster-scoped part (CRDs, ClusterRoles, operators), once per cluster, in "
        "--controller-namespace. app: MLRun in NAMESPACE, using an existing controller. "
        "controller+app: both, controller first",
    ),
    controller_namespace: Optional[str] = typer.Option(
        None,
        "--controller-namespace",
        metavar="NAMESPACE",
        help='The namespace of the controller release (default: "controller")',
    ),
    kube_context: Optional[str] = typer.Option(
        None,
        "--kube-context",
        metavar="CONTEXT",
        help="The kubeconfig context every kubectl and helm call targets (default: the "
        "current context)",
    ),
    ce_version: Optional[str] = typer.Option(
        None,
        "--ce-version",
        metavar="VERSION",
        help="Install this published mlrun-ce chart version (default: the newest stable one)",
    ),
    chart_path: Optional[str] = typer.Option(
        None,
        "--chart-path",
        metavar="DIR",
        help="Install from a local chart directory instead of the published repo — use "
        "./charts/mlrun-ce for this repo's own chart, on whatever branch is checked out. "
        "Its dependencies must be in charts/ already, or pass --update-dependencies.",
    ),
    devel: bool = typer.Option(
        False,
        "--devel",
        help="Without --ce-version: install the newest chart, prereleases (rc) included",
    ),
    update_dependencies: bool = typer.Option(
        False,
        "--update-dependencies",
        help="With --chart-path: fetch the chart dependencies requirements.lock names when "
        "charts/ lacks them (helm dependency build). Without it, missing ones stop the run.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help=(
            "Show what would happen without changing anything. Renders the chart via helm "
            "--dry-run=server, and on 'uninstall' reports what would be removed"
        ),
    ),
    non_interactive: bool = typer.Option(
        False,
        "--non-interactive",
        help="Never prompt; fail with exit 1 if a required value is missing "
        "(auto-set when CI=true)",
    ),
    config: Optional[str] = typer.Option(
        None,
        "--config",
        metavar="FILE",
        help="Read defaults from a ce-config.yaml file's 'installer:' block; any key it does "
        "not know stops the run. Flag/env values always win over the file. Can be combined "
        "with -f/--values. Examples: scripts/ce-config.local.yaml.example and "
        "scripts/ce-config.remote.yaml.example.",
    ),
    trigger_migrations: bool = typer.Option(
        False,
        "--trigger-migrations",
        help="On an upgrade, run the MLRun DB migrations Job for this run only "
        "(mlrunMigrations.enabled=true). The installer's values file always keeps it false, "
        "so a later plain helm upgrade does not run them again.",
    ),
) -> None:
    if version:
        print_version()
        raise typer.Exit(0)

    try:
        settings = Settings()
        # Before the first helm or kubectl call, whichever path the run takes.
        registry_password_from_env(settings)

        # Flag > env for every boolean toggle; bash seeded each from the env var and then
        # let the flag set it to true, which is the same OR.
        for attr, flag, env_var in (
            ("skip_registry_secret", skip_secret, "SKIP_REGISTRY_SECRET"),
            ("skip_validators", skip_validators, "SKIP_VALIDATORS"),
            ("show_progress", show_progress, "SHOW_PROGRESS"),
            ("uninstall", uninstall, "UNINSTALL"),
            ("hard_clean", hard_clean, "HARD_CLEAN"),
            ("delete_namespace", delete_namespace, "DELETE_NAMESPACE"),
            ("disable_system_monitoring", disable_system_monitoring, "DISABLE_SYSTEM_MONITORING"),
            ("disable_spark", disable_spark, "DISABLE_SPARK"),
            ("disable_mpi", disable_mpi, "DISABLE_MPI"),
            ("disable_model_monitoring", disable_model_monitoring, "DISABLE_MODEL_MONITORING"),
            ("local_registry", local_registry, "LOCAL_REGISTRY"),
            ("dry_run", dry_run, "DRY_RUN"),
            ("devel", devel, "DEVEL"),
            ("update_dependencies", update_dependencies, "UPDATE_DEPENDENCIES"),
            ("non_interactive", non_interactive, "NON_INTERACTIVE"),
            ("trigger_migrations", trigger_migrations, "TRIGGER_MIGRATIONS"),
        ):
            setattr(settings, attr, flag or env_true(env_var))
        # CI auto-enables non-interactive, matching the bash installer.
        settings.non_interactive = settings.non_interactive or env_true("CI")

        settings.values_file = values or ""
        settings.log_level = log_level or env_str("LOG_LEVEL")
        settings.kube_context = kube_context or env_str("KUBE_CONTEXT")
        settings.mode = mode or env_str("INSTALL_MODE")
        if controller_namespace:
            settings.controller_namespace = controller_namespace
        settings.ce_version = ce_version or env_str("CE_VERSION")
        settings.chart_path = chart_path or env_str("CHART_PATH")
        settings.ce_version_from_env = not ce_version and bool(settings.ce_version)
        settings.chart_path_from_env = not chart_path and bool(settings.chart_path)
        settings.config_file = config or env_str("CONFIG_FILE")

        settings.ingress_class = env_str("INGRESS_CLASS", DEFAULT_INGRESS_CLASS)
        settings.ingress_class_set_by_cli = bool(env_str("INGRESS_CLASS"))
        settings.enable_ingress = env_true("ENABLE_INGRESS")
        if enable_ingress is not None:
            settings.enable_ingress = True
            if enable_ingress:
                settings.ingress_class = enable_ingress
                settings.ingress_class_set_by_cli = True

        # The otel four-state is folded from raw argv rather than from the parsed flags,
        # because a MODE names a complete state and order decides the outcome.
        (
            settings.enable_otel_operator,
            settings.enable_otel_collector,
            settings.enable_otel_namespace_label,
            settings.enable_otel_instrumentation,
        ) = resolve_otel_flags(
            _RAW_ARGS,
            (
                env_true("ENABLE_OTEL_OPERATOR"),
                env_true("ENABLE_OTEL_COLLECTOR"),
                env_true("ENABLE_OTEL_NAMESPACE_LABEL"),
                env_true("ENABLE_OTEL_INSTRUMENTATION"),
            ),
        )
        settings.otel_set_by_cli = otel_flags_present(_RAW_ARGS)

        run(settings)
    except InstallerError as exc:
        point_at_debug_log(exc)
        raise typer.Exit(exc.code) from None
    except typer.Exit:
        raise
    except Exception:
        # A bug, not a reported failure: the traceback goes to the log, where a bug report
        # can carry it, and to the terminal when there is no log to hold it.
        if not debug_log_path():
            raise
        log_debug(traceback.format_exc())
        err.print("[ERROR] The installer hit an unexpected error.", style="red", markup=False)
        point_at_debug_log()
        raise typer.Exit(1) from None
    finally:
        close_debug_log()


def run(settings: Settings) -> None:
    # The config file goes first: it can set the log's path and level, and the version floors.
    load_config(settings)
    apply_log_level(settings)
    open_debug_log(settings.install_log_file, debug_log_header())
    apply_version_floors(settings)
    check_chart_source(settings)
    execute(settings)


def apply_log_level(settings: Settings) -> None:
    level = (settings.log_level or "info").lower()
    if level not in LOG_LEVELS:
        raise die(
            f"Unknown log level '{settings.log_level}' (from --log-level, LOG_LEVEL or "
            "installer.logLevel); expected info or warning."
        )
    settings.log_level = level
    set_log_level(level)


def debug_log_header() -> List[str]:
    return [
        f"mlrun-ce installer {installer_version()} debug log, {datetime.now().isoformat()}",
        f"argv: {' '.join(redact(_RAW_ARGS))}",
        f"python {platform.python_version()} on {platform.platform()}",
    ]


def point_at_debug_log(exc: Optional[InstallerError] = None) -> None:
    """A cancel is the user's answer, not a failure: there is nothing in the log to read."""
    path = debug_log_path()
    if path and not isinstance(exc, Cancelled):
        err.print(f"Full debug log: {path}", markup=False, highlight=False)


def click_exception_types() -> tuple:
    """The classes a click usage error can actually arrive as.

    typer >= 0.24 ships a vendored copy of click as `typer._click`, so a command built by
    `typer.main.get_command` raises that copy's `ClickException` — a different class from
    the one `import click` provides, and not a subclass of it. Which applies depends on the
    resolved typer version and therefore on the user's Python: 3.9 gets typer 0.23 and the
    real click, 3.10+ gets 0.27 and the vendored one.

    Catching only the real one left a bare traceback and exit 1 on 3.10+ where 3.9 printed
    one clean line and exited 2 — invisible until unknown options became fatal, because
    until then nothing routine reached click's own error path.
    """
    types = [click.ClickException]
    vendored = getattr(typer, "_click", None)
    if vendored is not None and vendored.ClickException is not click.ClickException:
        types.append(vendored.ClickException)
    return tuple(types)


def main(argv: Optional[Sequence[str]] = None) -> int:
    # A module global rather than a parameter: the typer command is invoked by click, so
    # there is no call site in between to thread the raw argv through.
    global _RAW_ARGS  # noqa: PLW0603
    raw = list(sys.argv[1:] if argv is None else argv)

    try:
        args = inject_default_command(raw)
    except InstallerError as exc:
        return exc.code

    verb, rest = args[0], args[1:]
    if verb == "help":
        rest = ["--help"]
    elif verb == "version":
        print_version()
        return 0
    elif verb == "uninstall":
        # The `uninstall` command and the older --uninstall flag are the same thing, so the
        # verb collapses into the flag and there is only ever one command to parse.
        rest = ["--uninstall", *rest]

    _RAW_ARGS = list(rest)

    try:
        normalized = normalize_argv(rest)
    except InstallerError as exc:
        return exc.code

    command = typer.main.get_command(app)
    try:
        # standalone_mode=False stops click calling sys.exit() itself, which is what lets
        # main() stay a plain int-returning function that tests can call. The catch is that
        # click then *returns* the code from a typer.Exit instead of propagating it, so the
        # return value has to be honoured or every in-command failure silently exits 0.
        result = command.main(
            args=normalized, prog_name="mlrun-ce-installer", standalone_mode=False
        )
    except SystemExit as exc:
        return int(exc.code or 0)
    except typer.Exit as exc:
        return exc.exit_code
    except click_exception_types() as exc:
        exc.show()
        return exc.exit_code
    except KeyboardInterrupt:
        return 130
    return result if isinstance(result, int) else 0
