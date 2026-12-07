# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Follow Executor contributors
"""Resumable container onboarding using only the host Python standard library."""

from __future__ import annotations

import argparse
import grp
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import gateway, gateway_docker
from .answers import NeedInput
from .config import ConfigError, load_config
from .local import exclusive, private_write

# Exact refusal raised by gateway.configure before it saves anything.
RECOVERY_PASSWORD_ERROR = "Use matching recovery passwords of exactly 8 printable ASCII characters"
# A line the setup console reads from an action's output; never carries secrets.
CONSOLE_MARK = "@@follow-console "
REBOOT_HINT = "Reboot during a maintenance window"


def command(args: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
    result = subprocess.run(args, text=True, capture_output=capture, check=False)
    if result.returncode:
        raise ConfigError(f"{Path(args[0]).name} failed (exit {result.returncode})")
    return result


def host_check() -> None:
    if os.getuid() == 0:
        raise ConfigError("Run as your Ubuntu login user, without sudo.")
    release = platform.freedesktop_os_release()
    if (platform.system() != "Linux" or platform.machine() != "aarch64"
            or release.get("ID") != "ubuntu" or release.get("VERSION_ID") != "24.04"):
        raise ConfigError("The container wizard supports Ubuntu 24.04 ARM64.")


def service_state(name: str, *, user: bool = True) -> str:
    return command(["systemctl", *(["--user"] if user else []), "show", name,
                    "-p", "ActiveState", "--value"]).stdout.strip()


def next_sunday_restart(settings: dict) -> datetime:
    zone = ZoneInfo(settings["timezone"])
    now = datetime.now(zone)
    sunday = now.date() + timedelta(days=(6 - now.weekday()) % 7)
    appointment = datetime.combine(sunday, gateway.parse_time(settings["sunday_restart"]), zone)
    return appointment if appointment > now else appointment + timedelta(weeks=1)


def docker_group_configured() -> bool:
    try:
        group = grp.getgrnam("docker")
        return os.getgid() == group.gr_gid or pwd.getpwuid(os.getuid()).pw_name in group.gr_mem
    except KeyError:
        return False


def local_docker_package() -> bool:
    result = subprocess.run(["dpkg-query", "-W", "-f=${Status}", "docker-ce"],
                            text=True, capture_output=True, check=False)
    return result.returncode == 0 and result.stdout.strip() == "install ok installed"


def docker_access() -> None:
    if docker_group_configured() and grp.getgrnam("docker").gr_gid not in (*os.getgroups(), os.getgid()):
        raise ConfigError("Docker group membership is saved but this login has not refreshed. "
                          "Reboot during a maintenance window, reconnect and rerun './follow-stack setup'.")
    gateway_docker.require_engine()
    security = json.loads(gateway_docker.command(["info", "--format", "{{json .SecurityOptions}}"]).stdout)
    if any("rootless" in option or "userns" in option for option in security):
        raise ConfigError("Use the local rootful Docker engine without user-namespace remapping.")
    # A fresh SSH shell can have Docker access while its user manager still cannot.
    pid = int(command(["systemctl", "show", f"user@{os.getuid()}.service",
                       "-p", "MainPID", "--value"]).stdout.strip())
    status = Path(f"/proc/{pid}/status").read_text()
    groups = next(line.split()[1:] for line in status.splitlines() if line.startswith("Groups:"))
    gid = str(Path("/var/run/docker.sock").stat().st_gid)
    if gid not in groups:
        raise ConfigError("The user service manager lacks Docker group access. Reboot during a maintenance "
                          "window, reconnect, and rerun './follow-stack setup'. No reboot was requested.")


def lingering() -> bool:
    return command(["loginctl", "show-user", str(os.getuid()), "-p", "Linger", "--value"]).stdout.strip() == "yes"


class Stack:
    def __init__(self, release: Path):
        self.release = gateway.safe_path(str(release))
        self.launcher = self.release / "follow-stack"
        bases = [os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config")),
                 os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state"))]
        if any(not value.startswith("/") or "," in value for value in bases):
            raise ConfigError("XDG directories must be absolute paths without commas.")
        self.config_base, self.state_base = (gateway.safe_path(value) for value in bases)
        self.config = self.config_base / "follow-executor/executor.json"
        self.state = self.state_base / "follow-executor"
        self.gateway_dir = self.config.parent / "gateway"
        self.pin = self.state / "container.image"
        identity = hashlib.sha256(str(self.config).encode()).hexdigest()[:12]
        self.unit = f"follow-executor-container-{identity}.service"
        self.unit_path = self.config_base / "systemd/user" / self.unit
        self.gateway_unit = Path.home() / ".config/systemd/user" / gateway.SERVICE
        # Answers submitted by the setup console; None for the terminal wizard.
        self.answers: dict | None = None

    def need(self, group: str) -> None:
        """In console mode, ask the console for a group of answers it has not sent."""
        if self.answers is not None and group not in self.answers:
            raise NeedInput(group)

    def console_event(self, **event) -> None:
        if self.answers is not None:
            print(CONSOLE_MARK + json.dumps(event, sort_keys=True), flush=True)

    def invoke(self, action: str, *options: str, stdin: str | None = None) -> int:
        env = dict(os.environ, DOCKER_HOST="unix:///var/run/docker.sock",
                   XDG_CONFIG_HOME=str(self.config_base), XDG_STATE_HOME=str(self.state_base),
                   FOLLOW_EXECUTOR_LAUNCHER="./follow-stack", FOLLOW_CHECK_QUOTES="1")
        for key in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            env.pop(key, None)
        return subprocess.run([str(self.release / "follow-container"), action, *options],
                              env=env, check=False,
                              input=None if stdin is None else stdin.encode()).returncode

    def invoke_required(self, action: str, *options: str, stdin: str | None = None) -> None:
        if self.invoke(action, *options, **({} if stdin is None else {"stdin": stdin})):
            raise ConfigError(f"'{action}' did not complete. Resolve the reported problem and rerun setup.")

    def maintenance_report(self, image_id: str) -> dict:
        env = dict(os.environ, DOCKER_HOST="unix:///var/run/docker.sock", FOLLOW_EXECUTOR_PROBE_IMAGE=image_id,
                   XDG_CONFIG_HOME=str(self.config_base), XDG_STATE_HOME=str(self.state_base))
        for key in ("DOCKER_CONTEXT", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            env.pop(key, None)
        result = subprocess.run([str(self.release / "follow-container"), "maintenance-check"],
                                env=env, text=True, capture_output=True, check=False)
        if result.returncode:
            raise ConfigError("Maintenance check failed. Verify account access, complete snapshots, no blocking positions and no working orders; "
                              "no services were changed. The journal may retain an existing halt.")
        return json.loads(result.stdout)

    def install_image(self, image_id: str) -> None:
        previous = os.environ.get("FOLLOW_EXECUTOR_IMAGE")
        try:
            os.environ["FOLLOW_EXECUTOR_IMAGE"] = image_id
            self.invoke_required("install")
        finally:
            if previous is None:
                os.environ.pop("FOLLOW_EXECUTOR_IMAGE", None)
            else:
                os.environ["FOLLOW_EXECUTOR_IMAGE"] = previous

    def require_idle(self) -> None:
        services = (("follow-executor.service", False), ("follow-executor.service", True), (self.unit, True))
        for name, user in services:
            if service_state(name, user=user) not in ("inactive", "failed"):
                raise ConfigError("An executor is running. Use an agreed flat-account maintenance window "
                                  "before setup; the wizard will not stop trading.")
        for name, user in services:
            enabled = subprocess.run(["systemctl", *(["--user"] if user else []),
                                      "is-enabled", "--quiet", name], check=False)
            if enabled.returncode == 0:
                raise ConfigError("An executor is enabled for automatic startup. Stop and disable it explicitly "
                                  "while flat before rerunning setup.")
        # Also detect CLI processes which are not managed by systemd.
        with exclusive(self.config.with_suffix(".json.lock")):
            if self.config.exists():
                current = self.current_config()
                with exclusive(current.journal_path.with_suffix(current.journal_path.suffix + ".lock")):
                    pass

    def require_gateway_ownership(self) -> None:
        fragment = command(["systemctl", "--user", "show", gateway.SERVICE,
                            "-p", "FragmentPath", "--value"]).stdout.strip()
        paths = {self.gateway_unit}
        if fragment:
            paths.add(Path(fragment))
        expected = f'ExecStart="{self.launcher}" gateway --config "{self.config}" run'
        for path in paths:
            if path.exists() and expected not in path.read_text().splitlines():
                raise ConfigError("An existing Gateway service belongs to another installation. "
                                  "Use a reviewed migration while flat; setup will not replace that service.")
        if service_state(gateway.SERVICE) not in ("inactive", "failed") and not self.gateway_unit.exists():
            raise ConfigError("A Gateway service is running without this wizard's unit. Review it before setup.")

    def current_config(self):
        current = load_config(self.config)
        if current.ibkr.host != "127.0.0.1":
            raise ConfigError("The combined setup requires Gateway on 127.0.0.1.")
        for path in (current.token_path, current.journal_path, current.ca_file):
            if path and (any(path.resolve().is_relative_to(base) for base in
                             (self.gateway_dir, self.state / "maintenance"))
                         or not any(path.resolve().is_relative_to(base) for base in (self.config.parent, self.state))):
                raise ConfigError("Existing token, journal or CA paths are outside the container mounts. "
                                  "Gateway and maintenance-backup directories are private to the host. "
                                  "Review migration without moving or resetting trading history.")
        return current

    def image_metadata(self) -> dict:
        path = self.release / "RELEASE.json"
        metadata = json.loads(path.read_text()) if path.exists() else {}
        image = metadata.get("executor_image", {})
        if (not re.fullmatch(r"sha256:[a-f0-9]{64}", image.get("id", ""))
                or image.get("platform") != "linux/arm64"
                or image.get("wheel_sha256") != metadata.get("wheel_sha256")):
            raise ConfigError("Use the combined container customer kit, which includes its verified executor image. "
                              "Maintainers: see docs/CONTAINER_SETUP.md.")
        return image

    def prepare_image(self, image: dict, *, changing: bool = False) -> None:
        if not changing and self.pin.exists() and self.pin.read_text().strip() != image["id"]:
            raise ConfigError("A different executor image is installed. Use the reviewed upgrade procedure; "
                              "setup does not change an installed image.")
        try:
            gateway_docker.command(["image", "inspect", "--format", "{{.Id}}", image["id"]])
        except gateway_docker.DockerUnavailable:
            archive = (self.release / image["archive"]).resolve()
            if not archive.is_relative_to(self.release):
                raise ConfigError("Invalid image archive path.")
            with archive.open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest()
            if digest != image["archive_sha256"]:
                raise ConfigError("Executor image checksum failed. Obtain the original customer archive.")
            print("Loading the verified executor image; this does not start it.", flush=True)
            gateway_docker.command(["load", "--input", str(archive)], capture=False, timeout=300)
        actual = gateway_docker.command(["image", "inspect", "--format",
                                         "{{.Id}} {{.Os}}/{{.Architecture}}", image["id"]]).stdout.strip()
        if actual != f"{image['id']} linux/arm64":
            raise ConfigError("The loaded executor image does not match this release.")

    def gateway_action(self, action: str, *, vnc: bool | None = None) -> int:
        self.require_gateway_ownership()
        # gateway.py checks only the native executor unit; it stays byte-identical
        # for reviewed upgrades, so check this release's container executor here.
        if action == "stop" and service_state(self.unit) not in ("inactive", "failed"):
            raise ConfigError("The executor is running and needs Gateway to manage exits. "
                              "While flat, run './follow-stack stop' first, then stop Gateway.")
        if action not in ("configure", "container-stop"):
            for name in ("gateway.json", "ibc.ini"):
                path = self.gateway_dir / name
                if not path.exists() and not path.is_symlink():
                    raise ConfigError(f"Gateway configuration is incomplete: {name} is missing. "
                                      "Rerun './follow-stack setup' to continue; saved account settings are reused.")
        if action != "container-stop" and (self.gateway_dir / "gateway.json").exists():
            # Deliberate reconfiguration can repair an interrupted credential save;
            # runtime/start still require the complete, consistent saved settings.
            settings = gateway.load_settings(self.gateway_dir, check_consistency=action != "configure")
            if settings.get("backend") != "docker":
                raise ConfigError("Existing native Gateway settings need a reviewed migration.")
        while True:
            try:
                result = gateway.dispatch(self.config, action, backend="docker" if action == "configure" else None,
                                          vnc=vnc, launcher=self.launcher)
                break
            except ConfigError as error:
                # gateway.py stays byte-identical for reviewed upgrades, so retry its
                # recovery-password refusal here. Nothing is saved before that check.
                if (action != "configure" or str(error) != RECOVERY_PASSWORD_ERROR
                        or self.answers is not None):
                    raise
                print("Recovery desktop password: use exactly 8 printable ASCII characters with no spaces, "
                      "entered twice identically. It is not your IBKR password. Nothing was saved; "
                      "the Gateway questions repeat. Press Ctrl+C to pause setup.", flush=True)
        if result == 0 and action in ("configure", "refresh"):
            private_write(self.gateway_unit, self.gateway_unit_text(gateway.load_settings(self.gateway_dir)))
            command(["systemctl", "--user", "daemon-reload"])
        return result

    def set_sunday_restart(self, sunday: str) -> int:
        self.require_gateway_ownership()
        self.require_idle()
        with exclusive(self.config.with_suffix(self.config.suffix + ".lock")):
            journal = self.current_config().journal_path
            with (exclusive(journal.with_suffix(journal.suffix + ".lock")),
                  exclusive(self.gateway_dir / "gateway.lock")):
                return self._save_sunday_restart(sunday)

    def _save_sunday_restart(self, sunday: str) -> int:
        gateway.require_stopped(gateway.SERVICE)
        gateway_docker.require_stopped(self.config)
        settings = gateway.load_settings(self.gateway_dir, check_consistency=False)
        if settings.get("backend") != "docker":
            raise ConfigError("Existing native Gateway settings need a reviewed migration.")
        gateway.validate_schedule(settings["timezone"], sunday, settings["daily_restart"])

        ini_path = self.gateway_dir / "ibc.ini"
        ini = ini_path.read_text()
        cold_restart = re.compile(r"^ColdRestartTime=.*$", re.MULTILINE)
        if len(cold_restart.findall(ini)) != 1:
            raise ConfigError("Gateway settings are inconsistent; rerun './follow-stack setup'.")
        # The JSON is committed last. Restore its time if a previous save was interrupted.
        gateway.parse_time(settings["sunday_restart"])
        previous_ini = cold_restart.sub(f"ColdRestartTime={settings['sunday_restart']}", ini)
        if previous_ini != ini:
            private_write(ini_path, previous_ini)
        gateway.load_settings(self.gateway_dir)
        if sunday != settings["sunday_restart"]:
            private_write(ini_path, cold_restart.sub(f"ColdRestartTime={sunday}", previous_ini))
            try:
                settings["sunday_restart"] = sunday
                private_write(self.gateway_dir / "gateway.json", json.dumps(settings, indent=2) + "\n")
            except OSError:
                private_write(ini_path, previous_ini)
                raise
        print(f"Saved Sunday Mobile prompt time at {sunday} {settings['timezone']}. Start Gateway to apply it.")
        return 0

    def gateway_unit_text(self, settings: dict) -> str:
        text = gateway.unit_text(self.config, self.release, settings["timezone"], "docker", launcher=self.launcher)
        # The supervisor must see the same pending-maintenance marker even when
        # the operator uses custom XDG paths absent from the user manager's env.
        environment = (f'Environment="XDG_CONFIG_HOME={self.config_base}"\n'
                       f'Environment="XDG_STATE_HOME={self.state_base}"\n')
        return text.replace("[Service]\n", "[Service]\n" + environment, 1)

    def setup(self, *, vnc: bool = True) -> int:
        print("Auto Quant container setup — rerun this command to resume.", flush=True)
        host_check()
        self.require_gateway_ownership()
        self.require_idle()
        image = self.image_metadata()
        print("1/5  Docker and startup permissions", flush=True)
        if not shutil.which("docker"):
            if input("Install Docker from its official Ubuntu repository using sudo? [y/N]: ").strip().lower() != "y":
                print("Paused. Install Docker, then rerun './follow-stack setup'.")
                return 3
            command([str(self.release / "scripts/install-docker.sh")], capture=False)
            print("Docker installed. Reboot during a maintenance window, reconnect and rerun './follow-stack setup'.")
            self.console_event(reboot=True)
            return 3
        if not docker_group_configured():
            if not local_docker_package():
                raise ConfigError("Docker permissions are incomplete and the supported local Docker Engine package "
                                  "is not installed. Review the existing runtime before continuing.")
            print("Docker is installed, but this login's Docker group setup is incomplete.")
            if input("Finish local Docker startup permissions using sudo? [y/N]: ").strip().lower() != "y":
                print("Paused. Rerun './follow-stack setup' to finish Docker permissions.")
                return 3
            command([str(self.release / "scripts/install-docker.sh")], capture=False)
            print("Docker permissions saved. Reboot during a maintenance window, reconnect and rerun './follow-stack setup'.")
            self.console_event(reboot=True)
            return 3
        docker_access()
        if not lingering():
            if input("Enable services after logout and reboot using sudo? [y/N]: ").strip().lower() != "y":
                print("Paused. Run 'sudo loginctl enable-linger $USER', then rerun setup.")
                return 3
            command(["sudo", "loginctl", "enable-linger", str(os.getuid())], capture=False)
            if not lingering():
                raise ConfigError("User lingering is still disabled; run './follow-stack doctor'.")

        print("2/5  Verified executor image and stopped service", flush=True)
        self.prepare_image(image)
        # An interrupted install can leave either the pin or unit missing. Reinstall
        # the SAME verified image while stopped; never reset configuration or state.
        self.install_image(image["id"])

        print("3/5  Account and personal relay access", flush=True)
        if not self.config.exists():
            if self.answers is None:
                self.invoke_required("configure")
            else:
                self.need("account")
                # Answers travel on stdin, never in argv or the environment.
                self.invoke_required("configure", "--answers-stdin", stdin=json.dumps(self.answers["account"]))
        current = self.current_config()
        print(f"Saved setup: {current.ibkr.account_type}, {current.size_label}. Credentials stay private.")

        print("4/5  Gateway login", flush=True)
        if not (self.gateway_dir / "gateway.json").exists():
            self.need("gateway")
            self.gateway_action("configure", vnc=vnc)
        settings = gateway.load_settings(self.gateway_dir)
        if (settings["mode"], settings["port"]) != (current.ibkr.account_type, current.ibkr.port):
            raise ConfigError("Gateway mode/port differs from the executor. Review saved settings before continuing.")
        if not self.gateway_unit.exists():
            self.gateway_action("refresh")
        self.gateway_action("start")
        print("Approve the expected IBKR Mobile prompt and finish any Gateway notices.")
        if settings.get("vnc"):
            print("On your computer: ssh -i YOUR_KEY -N -L 5901:127.0.0.1:5901 YOUR_USER@YOUR_VM")
            print("Then open your VNC viewer at localhost:5901 (TigerVNC: localhost::5901).")
        if input("After login, press Enter to check readiness, or type later to pause: ").strip():
            print("Saved. Gateway stays available for login. Resume with './follow-stack setup'. Trading is stopped.")
            return 3
        print("5/5  Relay, account, journal and margin checks", flush=True)
        self.console_event(step="readiness")
        result = self.invoke("check", "--quotes")
        if result:
            print("Readiness checks did not pass. Resolve the reported issue, then rerun './follow-stack setup'.")
            print("For a login dialog use the private VNC screen. Trading has not been started.")
            return result
        print("Setup checks passed, including a live quote for the selected contract.")
        print(f"Review {current.ibkr.account_type}, {current.size_label}; then explicitly run './follow-stack start'.")
        print("Trading is stopped. Optional notifications: ./follow-stack discord link")
        return 0

    def start(self) -> int:
        host_check()
        docker_access()
        self.require_gateway_ownership()
        self.require_idle()
        if not lingering():
            raise ConfigError("Run setup to enable services after logout and reboot.")
        missing = [label for path, label in (
            (self.pin, "executor image installation (step 2/5)"),
            (self.unit_path, "executor service (step 2/5)"),
            (self.config, "account configuration (step 3/5)"),
            (self.gateway_dir / "gateway.json", "Gateway configuration (step 4/5)"),
            (self.gateway_unit, "Gateway service (step 4/5)"),
        ) if not path.exists()]
        if missing:
            raise ConfigError("Setup is incomplete: missing " + ", ".join(missing)
                              + ". Rerun './follow-stack setup' to continue; saved account settings are reused.")
        if self.pin.read_text().strip() != self.image_metadata()["id"]:
            raise ConfigError("Installed executor image differs from this release; review the upgrade.")
        current = self.current_config()
        confirmation = f"START {current.ibkr.account_type.upper()} {current.size_label}"
        print("Starting will check readiness, enable automatic recovery and begin following trading signals.")
        if input(f"Type {confirmation} to continue: ").strip() != confirmation:
            print("Cancelled. No trading start requested.")
            return 3
        return self.invoke("start")

    def doctor(self) -> int:
        host_check()
        print("Host: Ubuntu 24.04 ARM64; standard-library controller available.")
        docker_access()
        print("Docker: local engine and user service permissions ready.")
        print(f"Startup after logout/reboot: {'enabled' if lingering() else 'needs setup'}")
        print(f"Executor configuration: {'saved' if self.config.exists() else 'needs setup'}")
        print(f"Executor service: {service_state(self.unit)}")
        gateway_saved = (self.gateway_dir / "gateway.json").exists()
        print(f"Gateway configuration: {'saved' if gateway_saved else 'needs setup (step 4/5)'}")
        print(f"Gateway service definition: {'installed' if self.gateway_unit.exists() else 'missing (step 4/5)'}")
        print(f"Gateway service: {service_state(gateway.SERVICE)} (process state, not login readiness)")
        print("Continue setup: ./follow-stack setup; check broker/relay while stopped: ./follow-stack check")
        return 0

    def facts(self) -> dict:
        """The doctor's findings as data for the setup console; never raises or prompts."""

        def problem(check) -> str | None:
            try:
                check()
            except (ConfigError, OSError, subprocess.SubprocessError, ValueError, KeyError) as exc:
                return str(exc)
            return None

        def state(name: str) -> str:
            try:
                return service_state(name)
            except (ConfigError, OSError):
                return "unknown"

        report: dict = {"host_problem": problem(host_check),
                        "docker_installed": shutil.which("docker") is not None}
        report["docker_problem"] = (problem(docker_access) if report["docker_installed"]
                                    else "Docker is not installed.")
        try:
            report["lingering"] = lingering()
        except (ConfigError, OSError):
            report["lingering"] = False
        try:
            image_id = self.image_metadata()["id"]
            report["image_installed"] = (self.pin.exists() and self.unit_path.exists()
                                         and self.pin.read_text().strip() == image_id)
        except (ConfigError, OSError, ValueError, KeyError):
            report["image_installed"] = False
        report["config_saved"] = self.config.exists()
        report["config"] = None
        if report["config_saved"]:
            try:
                current = self.current_config()
                report["config"] = {
                    "mode": current.ibkr.account_type, "account": current.ibkr.account,
                    "size": current.size_label,
                    "start_phrase": f"START {current.ibkr.account_type.upper()} {current.size_label}",
                }
            except (ConfigError, OSError, ValueError, KeyError) as exc:
                report["config_problem"] = str(exc)
        report["gateway_saved"] = (self.gateway_dir / "gateway.json").exists()
        report["gateway"] = None
        if report["gateway_saved"]:
            try:
                settings = gateway.load_settings(self.gateway_dir, check_consistency=False)
                report["gateway"] = {key: settings.get(key) for key in (
                    "mode", "port", "vnc", "timezone", "daily_restart", "sunday_restart")}
                report["gateway"]["next_sunday_restart"] = next_sunday_restart(settings).isoformat()
            except (ConfigError, OSError, ValueError, KeyError) as exc:
                report["gateway_problem"] = str(exc)
        report["gateway_unit_installed"] = self.gateway_unit.exists()
        report["executor_service"] = state(self.unit)
        report["gateway_service"] = state(gateway.SERVICE)
        return report

    def console_run(self, action: str, answers: dict) -> int:
        """Run one setup-console action with the console's answers in place of prompts."""
        from .answers import HOST_PROMPTS, scripted
        from .maintenance import require_complete

        self.answers = answers
        try:
            with scripted(HOST_PROMPTS, answers):
                if action == "reboot":
                    host_check()
                    self.require_idle()
                    print("Restarting the VM. Reconnect with the same SSH command in a minute or two.", flush=True)
                    command(["sudo", "-n", "systemctl", "reboot"])
                    return 0
                require_complete(self)
                with exclusive(self.state / "stack-setup.lock"):
                    if action == "setup":
                        gateway_answers = answers.get("gateway")
                        vnc = not isinstance(gateway_answers, dict) or gateway_answers.get("vnc") is not False
                        return self.setup(vnc=vnc)
                    if action == "start":
                        return self.start()
                raise ConfigError(f"Unknown console action: {action}")
        except NeedInput as need:
            self.console_event(need=need.group)
            return 10
        except ConfigError as exc:
            if REBOOT_HINT in str(exc):
                self.console_event(reboot=True)
            raise


def main(release: Path, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="follow-stack", description="Set up Gateway and executor containers; setup never starts trading.")
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("setup", help="resume private setup and readiness checks")
    setup.add_argument("--no-vnc", action="store_true", help="disable recovery desktop for a new setup")
    commands.add_parser("doctor", help="check host, permissions and saved setup without changing services")
    console = commands.add_parser("console", help="open the private setup console in your browser over SSH")
    console.add_argument("--port", type=int, default=8765, help="local port on 127.0.0.1 (default 8765)")
    run = commands.add_parser("console-run", help=argparse.SUPPRESS)
    run.add_argument("action", choices=("setup", "start", "reboot"))
    commands.add_parser("start", help="explicitly confirm trading, then check and start")
    upgrade = commands.add_parser("upgrade", help="switch compatible releases while flat; leave both services stopped")
    upgrade.add_argument("--from", dest="source", type=Path, required=True, help="retained installed release directory")
    commands.add_parser("rollback", help="restore the previous compatible release without restoring old trading history")
    gw = commands.add_parser("gateway", help="manage Gateway login and private recovery")
    gw.add_argument("--config", type=Path, help=argparse.SUPPRESS)
    gw.add_argument("action", choices=("configure", "start", "stop", "status", "logs", "refresh", "run", "container-stop", "sunday-time"))
    gw.add_argument("--vnc", action=argparse.BooleanOptionalAction, default=None)
    gw.add_argument("--time", help="Sunday Mobile prompt time (HH:MM in the configured Gateway timezone)")
    delegated = ("check", "stop", "status", "service-status", "logs", "settings", "discord", "watch", "resume")
    for name in delegated:
        commands.add_parser(name, help=f"executor {name}", add_help=False)
    args, options = parser.parse_known_args(argv)
    if options and args.command not in delegated:
        parser.error("unrecognized arguments: " + " ".join(options))
    os.umask(0o077)
    try:
        if ((args.command in ("setup", "start", "upgrade", "rollback") or args.command == "gateway" and args.action == "configure")
                and not sys.stdin.isatty()):
            raise ConfigError("Run this interactive command in your own terminal. Keep credentials out of chat.")
        stack = Stack(release)
        from .maintenance import require_complete, switch

        if args.command in ("setup", "start") or args.command == "gateway" and args.action in ("configure", "start", "run", "refresh", "sunday-time"):
            require_complete(stack)
        if args.command in ("upgrade", "rollback"):
            with exclusive(stack.state / "stack-setup.lock"):
                return switch(stack, args.source if args.command == "upgrade" else None, rollback=args.command == "rollback")
        if args.command == "gateway":
            if args.config:
                # Absolute identity is embedded in the supervisor unit, independent
                # of the user manager's XDG environment.
                stack.config = gateway.safe_path(str(args.config))
                stack.gateway_dir = stack.config.parent / "gateway"
            if args.action == "sunday-time":
                if args.time is None or args.vnc is not None:
                    raise ConfigError("Use 'gateway sunday-time --time HH:MM'.")
                with exclusive(stack.state / "stack-setup.lock"):
                    return stack.set_sunday_restart(args.time)
            if args.time is not None:
                raise ConfigError("--time applies only to 'gateway sunday-time'.")
            return stack.gateway_action(args.action, vnc=args.vnc)
        if args.command in ("setup", "start"):
            with exclusive(stack.state / "stack-setup.lock"):
                return stack.setup(vnc=not args.no_vnc) if args.command == "setup" else stack.start()
        if args.command == "doctor":
            return stack.doctor()
        if args.command == "console":
            from .console import serve

            return serve(stack, port=args.port)
        if args.command == "console-run":
            # Started only by the console, which sends one JSON object on stdin.
            raw = sys.stdin.read(65536)
            answers = json.loads(raw) if raw.strip() else {}
            if not isinstance(answers, dict):
                raise ConfigError("Console answers must be a JSON object.")
            return stack.console_run(args.action, answers)
        if args.command == "check":
            print(f"Gateway process: {service_state(gateway.SERVICE)} (account and quotes checked below).", flush=True)
            if "--skip-broker" not in options:
                return stack.invoke("check", "--quotes", *options)
        return stack.invoke(args.command, *options)
    except (ConfigError, OSError, ValueError, RuntimeError, KeyError, sqlite3.Error) as exc:
        print(f"follow-stack: {exc}", file=sys.stderr)
        return 2
    except (EOFError, KeyboardInterrupt):
        next_step = "rollback" if args.command in ("upgrade", "rollback") else "setup"
        print(f"Paused. Saved configuration is retained; use './follow-stack {next_step}' to recover.", file=sys.stderr)
        return 130
