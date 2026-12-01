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
"""--mode: the controller and app releases of a multi-namespace install."""

import io
import json
import tarfile

import pytest

from ce_installer import cli, config, helm_ops, modes, validators
from ce_installer.console import Cancelled, InstallerError
from ce_installer.shell import Result

CONTROLLER = {"name": "mlrun-ce-controller", "namespace": "controller", "chart": "mlrun-ce-0.12.0"}


def releases(*listed, modes_by_name=None, recorder=None):
    """A helm stand-in listing `listed`, each answering `helm get values` with its mode."""
    answers = {"list": Result(0, json.dumps(list(listed)))}
    for name, mode in (modes_by_name or {}).items():
        answers[f"get values {name} "] = Result(0, json.dumps({"installerMode": mode}))
    return recorder(answers)


@pytest.fixture
def cluster(monkeypatch, recorder):
    """Point helm_ops' and modes' helm at one listing."""

    def install(*listed, modes_by_name=None):
        rec = releases(*listed, modes_by_name=modes_by_name, recorder=recorder)
        monkeypatch.setattr(helm_ops, "helm", rec)
        monkeypatch.setattr(modes, "helm", rec)
        return rec

    return install


def app_settings(settings, **changes):
    settings.mode = "app"
    settings.controller_namespace = "controller"
    for key, value in changes.items():
        setattr(settings, key, value)
    return settings


# ------------------------------------------------------------------------------------------
# Resolving the mode
# ------------------------------------------------------------------------------------------


def test_no_mode_is_the_single_release_install(settings):
    modes.resolve_mode(settings)

    assert settings.mode == "full"
    assert (settings.namespace, settings.release_name) == ("mlrun", "mlrun-ce")


def test_an_unknown_mode_is_refused_with_the_choices(settings):
    settings.mode = "admin"

    with pytest.raises(InstallerError):
        modes.resolve_mode(settings)


def test_a_controller_run_targets_the_controller_namespace_and_its_own_values_file(
    settings, tmp_path
):
    settings.mode = "controller"
    settings.generated_values_file = str(tmp_path / "mlrun-ce-values.yaml")

    modes.resolve_mode(settings)

    assert settings.namespace == "controller"
    assert settings.release_name == "mlrun-ce-controller"
    # Two releases, two files: controller+app must not have one overwrite the other.
    assert settings.generated_values_file.endswith("mlrun-ce-values-controller.yaml")


def test_an_app_cannot_go_into_the_controller_namespace(settings):
    app_settings(settings, namespace="controller")

    with pytest.raises(InstallerError):
        modes.resolve_mode(settings)


def test_the_controller_refuses_the_app_only_options(settings):
    settings.mode = "controller"
    settings.local_registry = True

    with pytest.raises(InstallerError):
        modes.resolve_mode(settings)


def test_the_config_file_sets_the_mode_unless_a_flag_did(settings, tmp_path):
    path = tmp_path / "ce-config.yaml"
    path.write_text("installer:\n  mode: controller\n  controllerNamespace: platform\n")
    settings.config_file = str(path)

    config.load_config(settings)
    assert (settings.mode, settings.controller_namespace) == ("controller", "platform")

    settings.mode, settings.controller_namespace = "app", "ctl"
    config.load_config(settings)
    assert (settings.mode, settings.controller_namespace) == ("app", "ctl")


def test_controller_and_app_split_keeps_the_app_options_off_the_controller(settings):
    settings.mode = "controller+app"
    settings.controller_namespace = "controller"
    settings.values_file = "mine.yaml"
    settings.local_registry = True

    controller, app = modes.split_phases(settings)

    assert (controller.mode, controller.namespace, controller.values_file) == (
        "controller",
        "controller",
        "",
    )
    assert not controller.local_registry
    assert (app.mode, app.namespace, app.values_file) == ("app", "mlrun", "mine.yaml")
    assert app.controller_in_this_run


# ------------------------------------------------------------------------------------------
# Releases already in the cluster
# ------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "mode"),
    [
        ({"installerMode": "app"}, "app"),
        # Installed with plain helm and the chart's files: told by what each file sets.
        ({"mlrun": {"enabled": False}}, "controller"),
        ({"nuclio": {"crd": {"create": False}}}, "app"),
        ({"global": {"registry": {"url": "x"}}}, "full"),
    ],
)
def test_a_release_mode_is_read_from_its_marker_or_its_values(
    settings, monkeypatch, recorder, values, mode
):
    monkeypatch.setattr(modes, "helm", recorder(default=Result(0, json.dumps(values))))

    assert modes.release_mode(settings, "r", "ns") == mode


def test_an_app_beside_a_full_release_is_refused(settings, cluster):
    full = {"name": "mlrun-ce", "namespace": "mlrun", "chart": "mlrun-ce-0.12.0"}
    cluster(full, modes_by_name={"mlrun-ce": "full"})

    with pytest.raises(InstallerError):
        modes.refuse_conflicting_releases(app_settings(settings, namespace="team-a"))


def test_a_second_controller_is_refused(settings, cluster):
    cluster(CONTROLLER, modes_by_name={"mlrun-ce-controller": "controller"})
    settings.mode = "controller"
    settings.controller_namespace = "platform"
    modes.resolve_mode(settings)

    with pytest.raises(InstallerError):
        modes.refuse_conflicting_releases(settings)


def test_a_namespace_that_already_has_an_app_is_refused_even_under_another_name(settings, cluster):
    other = {"name": "team-a-mlrun", "namespace": "team-a", "chart": "mlrun-ce-0.12.0"}
    cluster(other, modes_by_name={"team-a-mlrun": "app"})

    with pytest.raises(InstallerError):
        modes.refuse_conflicting_releases(app_settings(settings, namespace="team-a"))


def test_an_app_release_name_is_unique_across_namespaces(settings, cluster):
    # Each app release owns a ClusterRole named after it.
    other = {"name": "mlrun-ce", "namespace": "team-a", "chart": "mlrun-ce-0.12.0"}
    cluster(other, modes_by_name={"mlrun-ce": "app"})

    with pytest.raises(InstallerError):
        modes.refuse_conflicting_releases(app_settings(settings, namespace="team-b"))


def test_a_release_keeps_its_mode(settings, cluster):
    own = {"name": "mlrun-ce", "namespace": "mlrun", "chart": "mlrun-ce-0.12.0"}
    cluster(own, modes_by_name={"mlrun-ce": "full"})

    with pytest.raises(InstallerError):
        modes.refuse_conflicting_releases(app_settings(settings))


def test_an_app_beside_the_controller_records_both_versions(settings, cluster):
    own = {"name": "mlrun-ce", "namespace": "mlrun", "chart": "mlrun-ce-0.11.0"}
    cluster(CONTROLLER, own, modes_by_name={"mlrun-ce-controller": "controller", "mlrun-ce": "app"})
    app_settings(settings)

    modes.refuse_conflicting_releases(settings)

    assert settings.controller_chart_version == "0.12.0"
    assert settings.installed_chart_version == "0.11.0"


def test_a_controller_in_another_namespace_is_named(settings, cluster, capture_logs):
    cluster(CONTROLLER, modes_by_name={"mlrun-ce-controller": "controller"})

    with pytest.raises(InstallerError) as raised:
        modes.refuse_conflicting_releases(app_settings(settings, controller_namespace="platform"))

    assert "--controller-namespace controller" in str(raised.value)


def test_a_user_who_cannot_list_every_namespace_is_checked_in_their_own(
    settings, monkeypatch, recorder
):
    rec = recorder({"--all-namespaces": Result(1, "", "forbidden"), "list": Result(0, "[]")})
    monkeypatch.setattr(helm_ops, "helm", rec)
    monkeypatch.setattr(modes, "helm", rec)

    modes.refuse_conflicting_releases(app_settings(settings))

    assert rec.ran("list --namespace mlrun")


@pytest.mark.parametrize(
    ("target", "refused"), [("0.13.0", True), ("0.12.0", False), ("0.11.0", False)]
)
def test_an_app_may_not_be_newer_than_its_controller(settings, target, refused):
    app_settings(settings, controller_chart_version="0.12.0", ce_version=target)

    if refused:
        with pytest.raises(InstallerError):
            modes.refuse_an_app_newer_than_its_controller(settings)
    else:
        modes.refuse_an_app_newer_than_its_controller(settings)


# ------------------------------------------------------------------------------------------
# Preflight
# ------------------------------------------------------------------------------------------


def test_a_namespace_user_is_told_which_rights_are_missing_and_how_to_avoid_them(
    settings, monkeypatch, recorder, capture_logs
):
    logs = capture_logs(modes)
    rec = recorder({"can-i create clusterroles": Result(0, "no"), "can-i": Result(0, "yes")})
    monkeypatch.setattr(modes, "kubectl", rec)
    app_settings(settings, mode_values={"opentelemetry": {"collector": {"enabled": True}}})

    assert not modes.validate_mode(settings)
    assert any("clusterroles" in line and "--enable-otel off" in line for line in logs)


def test_turning_the_collector_off_drops_the_clusterrole_right(settings, monkeypatch, recorder):
    rec = recorder({"can-i create clusterroles": Result(0, "no"), "can-i": Result(0, "yes")})
    monkeypatch.setattr(modes, "kubectl", rec)
    app_settings(settings, otel_set_by_cli=True, enable_otel_collector=False)

    assert modes.validate_mode(settings)


def test_an_app_without_a_controller_points_an_admin_at_controller_and_app(
    settings, monkeypatch, recorder, capture_logs
):
    logs = capture_logs(modes)
    rec = recorder({"get crd": Result(1, "", "not found"), "can-i": Result(0, "yes")})
    monkeypatch.setattr(modes, "kubectl", rec)

    assert not modes.validate_mode(app_settings(settings))
    assert any("--mode controller+app" in line for line in logs)


def test_an_object_the_user_may_not_read_is_not_reported_missing(settings, monkeypatch, recorder):
    rec = recorder({"get ": Result(1, "", "Error from server (Forbidden): ...")})
    monkeypatch.setattr(modes, "kubectl", rec)

    assert modes.controller_objects_missing(app_settings(settings)) == []


def test_controller_and_app_does_not_look_for_the_controller_it_is_about_to_install(
    settings, monkeypatch, recorder
):
    rec = recorder({"get crd": Result(1, "", "not found"), "can-i": Result(0, "yes")})
    monkeypatch.setattr(modes, "kubectl", rec)

    assert modes.validate_mode(app_settings(settings, controller_in_this_run=True))
    assert not rec.ran("get crd")


# ------------------------------------------------------------------------------------------
# Values and the helm command
# ------------------------------------------------------------------------------------------


def test_an_app_release_writes_its_namespaces_over_the_files_hard_coded_ones(settings):
    app_settings(settings, namespace="team-a", controller_namespace="platform")

    values = helm_ops.set_flags_to_values(helm_ops.build_set_flags(settings))

    assert values["spark-operator"]["spark"]["jobNamespaces"] == ["team-a"]
    assert values["kafka"]["rbac"]["operatorNamespace"] == "platform"
    assert values["installerMode"] == "app"


def test_the_controller_gets_no_registry_or_component_values(settings):
    settings.mode = "controller"
    settings.registry_url = "index.docker.io/me"
    settings.disable_spark = True

    values = helm_ops.set_flags_to_values(helm_ops.build_set_flags(settings))

    assert values == {"installerMode": "controller"}


def test_an_app_release_leaves_the_crds_to_the_controller(settings):
    app_settings(settings, mode_values_file="/chart/non_admin_installation_values.yaml")
    settings.values_file = "mine.yaml"
    settings.chart_ref = "mlrun-ce/mlrun-ce"

    cmd = helm_ops.build_helm_install_command(settings, "installer.yaml")

    values = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--values"]
    assert values == ["/chart/non_admin_installation_values.yaml", "mine.yaml", "installer.yaml"]
    assert "--skip-crds" in cmd


def test_the_app_files_nodeports_move_when_taken(settings, monkeypatch, recorder):
    # A port the mode file sets is a default, not the user's choice: a second app namespace
    # must get a free one instead of a refusal.
    app_settings(
        settings,
        mode_values={
            "jupyterNotebook": {"service": {"type": "NodePort", "nodePort": 30040}},
            "kube-prometheus-stack": {"enabled": False},
        },
    )
    monkeypatch.setattr(
        validators, "kubectl", recorder(default=Result(0, "team-a/jupyter/other 30040\n"))
    )

    assert validators.resolve_nodeport_conflicts(settings)
    assert settings.node_ports["jupyterNotebook.service.nodePort"] == 30041
    # Prometheus is off in the app file, so its ports are not this release's to hold.
    assert "kube-prometheus-stack.grafana.service.nodePort" not in settings.node_ports


# ------------------------------------------------------------------------------------------
# Controller CRDs
# ------------------------------------------------------------------------------------------


def _packed_subchart(path, name, crd):
    with tarfile.open(path, "w:gz") as archive:
        data = crd.encode()
        info = tarfile.TarInfo(f"{name}/crds/{name}.yaml")
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))


def test_a_controller_upgrade_applies_the_crds_helm_skips(
    settings, monkeypatch, recorder, tmp_path
):
    charts = tmp_path / "charts"
    charts.mkdir()
    _packed_subchart(charts / "spark-operator-2.1.0.tgz", "spark-operator", "a: 1\n")
    _packed_subchart(charts / "strimzi-kafka-operator-0.48.tgz", "strimzi-kafka-operator", "b: 2\n")
    rec = recorder()
    monkeypatch.setattr(modes, "kubectl", rec)
    settings.mode = "controller"
    settings.chart_path = str(tmp_path)
    settings.installed_chart_version = "0.11.0"

    modes.reconcile_controller_crds(settings)

    assert len(rec.argv_containing("apply --server-side --force-conflicts")) == 2
    assert rec.inputs == ["a: 1\n", "b: 2\n"]


def test_a_first_controller_install_leaves_the_crds_to_helm(settings, monkeypatch, recorder):
    rec = recorder()
    monkeypatch.setattr(modes, "kubectl", rec)
    settings.mode = "controller"

    modes.reconcile_controller_crds(settings)

    assert rec.calls == []


# ------------------------------------------------------------------------------------------
# Uninstall and controller+app ordering
# ------------------------------------------------------------------------------------------


def test_the_controller_is_not_uninstalled_under_running_apps_unattended(settings, cluster):
    app = {"name": "mlrun-ce", "namespace": "team-a", "chart": "mlrun-ce-0.12.0"}
    cluster(CONTROLLER, app, modes_by_name={"mlrun-ce-controller": "controller", "mlrun-ce": "app"})
    settings.mode, settings.non_interactive = "controller", True
    modes.resolve_mode(settings)

    with pytest.raises(InstallerError):
        modes.refuse_an_unsafe_uninstall(settings)


def test_uninstalling_the_controller_under_apps_needs_its_namespace_typed(
    settings, cluster, monkeypatch
):
    app = {"name": "mlrun-ce", "namespace": "team-a", "chart": "mlrun-ce-0.12.0"}
    cluster(CONTROLLER, app, modes_by_name={"mlrun-ce-controller": "controller", "mlrun-ce": "app"})
    settings.mode = "controller"
    modes.resolve_mode(settings)

    monkeypatch.setattr("builtins.input", lambda: "yes")
    with pytest.raises(Cancelled):
        modes.refuse_an_unsafe_uninstall(settings)

    monkeypatch.setattr("builtins.input", lambda: "controller")
    modes.refuse_an_unsafe_uninstall(settings)


@pytest.mark.parametrize(
    ("uninstall", "order"),
    [
        (False, ["prepare controller", "prepare app", "apply controller", "apply app"]),
        (True, ["uninstall app", "uninstall controller"]),
    ],
)
def test_controller_and_app_installs_the_controller_first_and_removes_it_last(
    settings, monkeypatch, uninstall, order
):
    calls = []
    monkeypatch.setattr(cli, "prepare", lambda s: calls.append(f"prepare {s.mode}") or False)
    monkeypatch.setattr(cli, "apply", lambda s, _: calls.append(f"apply {s.mode}"))
    monkeypatch.setattr(cli, "uninstall", lambda s: calls.append(f"uninstall {s.mode}"))
    monkeypatch.setattr(cli, "confirm_target", lambda s: None)
    settings.mode, settings.uninstall = "controller+app", uninstall
    modes.resolve_mode(settings)

    cli.execute_both(*modes.split_phases(settings))

    assert calls == order
