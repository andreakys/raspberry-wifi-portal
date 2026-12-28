"""A small in-memory stand-in for nmcli, used to test command sequences."""

from __future__ import annotations

import configparser
from pathlib import Path
from subprocess import CompletedProcess


class FakeNmcli:
    def __init__(
        self,
        connections: dict[str, str] | None = None,
        *,
        wifi_devices: tuple[str, ...] = ("wlan0",),
        failing_up: set[str] | None = None,
        connectivity: str = "connected",
        active: dict[str, str] | None = None,
        reject_keyfiles: bool = False,
    ) -> None:
        # Profile name -> {"uuid", "ssid", "autoconnect", ...}
        self.profiles = {
            name: {"uuid": f"uuid-{name}", "ssid": ssid, "autoconnect": "yes"}
            for name, ssid in (connections or {}).items()
        }
        self.wifi_devices = wifi_devices
        self.failing_up = set(failing_up or set())
        self.connectivity = connectivity
        self.active = dict(active or {})  # device -> profile name
        self.reject_keyfiles = reject_keyfiles
        self.calls: list[list[str]] = []
        self.keyfiles: list[str] = []

    @property
    def connections(self) -> set[str]:
        return set(self.profiles)

    def __call__(self, command: list[str], **_: object) -> CompletedProcess[str]:
        args = command[1:]
        self.calls.append(args)
        return self._handle(args)

    def _ok(self, stdout: str = "") -> CompletedProcess[str]:
        return CompletedProcess(["nmcli"], 0, stdout=stdout, stderr="")

    def _fail(self, stderr: str) -> CompletedProcess[str]:
        return CompletedProcess(["nmcli"], 4, stdout="", stderr=stderr)

    def _find(self, key: str) -> str | None:
        for name, profile in self.profiles.items():
            if key in {name, profile["uuid"]}:
                return name
        return None

    def _device_of(self, name: str) -> str:
        return next((dev for dev, active in self.active.items() if active == name), "")

    def _handle(self, args: list[str]) -> CompletedProcess[str]:
        if "status" in args and "device" in args:
            return self._ok(self._device_status(args[args.index("-f") + 1]))
        if args[:4] == ["-t", "-g", "STATE", "general"]:
            return self._ok(self.connectivity)
        if "show" in args and "connection" in args:
            return self._connection_show(args)
        if args[:2] == ["connection", "load"]:
            return self._load(args[2])
        if args[:2] == ["connection", "add"]:
            name = args[args.index("con-name") + 1]
            self.profiles[name] = {"uuid": f"uuid-{name}", "ssid": "", "autoconnect": "yes"}
            return self._ok()
        if args[:1] == ["connection"] and args[1] in {"delete", "modify", "up", "down"}:
            name = self._find(args[2])
            if name is None:
                return self._fail(f"Error: unknown connection '{args[2]}'.")
            return getattr(self, f"_{args[1]}")(name, args[3:])
        return self._ok()

    def _device_status(self, fields: str) -> str:
        rows = []
        for device in self.wifi_devices:
            active = self.active.get(device, "")
            values = {
                "DEVICE": device,
                "TYPE": "wifi",
                "STATE": "connected" if active else "disconnected",
                "CONNECTION": active,
            }
            rows.append(":".join(values[field] for field in fields.split(",")))
        return "\n".join(rows)

    def _connection_show(self, args: list[str]) -> CompletedProcess[str]:
        fields = args[args.index("-f" if "-f" in args else "-g") + 1].split(",")
        target = args[args.index("show") + 1 :]
        if target and target[0] != "--active":
            name = self._find(target[0])
            if name is None:
                return self._fail("Error: no such connection profile.")
            profile = self.profiles[name]
            values = {
                "connection.uuid": profile["uuid"],
                "connection.interface-name": profile.get("connection.interface-name", ""),
                "802-11-wireless.ssid": profile["ssid"],
                "connection.autoconnect": profile["autoconnect"],
                **{key: value for key, value in profile.items() if key.startswith("ipv4.")},
            }
            if "-g" in args:
                return self._ok("\n".join(values.get(field, "") for field in fields))
            return self._ok("\n".join(f"{field}:{values.get(field, '')}" for field in fields))
        rows = []
        for name, profile in self.profiles.items():
            device = self._device_of(name)
            if target and not device:
                continue
            values = {
                "NAME": name.removesuffix("#old").replace(":", "\\:"),
                "UUID": profile["uuid"],
                "TYPE": "802-11-wireless",
                "DEVICE": device,
                "AUTOCONNECT": profile["autoconnect"],
            }
            rows.append(":".join(values[field] for field in fields))
        return self._ok("\n".join(rows))

    def _load(self, path: str) -> CompletedProcess[str]:
        if self.reject_keyfiles:
            # The real command also exits with 0 here.
            return CompletedProcess(["nmcli"], 0, "", f"Could not load file '{path}'")
        text = Path(path).read_text(encoding="utf-8")
        self.keyfiles.append(text)
        parser = configparser.RawConfigParser(delimiters=("=",))
        parser.optionxform = str  # type: ignore[assignment,method-assign]
        parser.read_string(text)
        codes = parser["wifi"]["ssid"].strip(";").split(";")
        name = parser["connection"]["id"]
        old = self.profiles.pop(name, None)
        if old and old["uuid"] != parser["connection"]["uuid"]:
            # NetworkManager allows two profiles with the same name.
            self.profiles[f"{name}#old"] = old
        self.profiles[name] = {
            "uuid": parser["connection"]["uuid"],
            "ssid": bytes(int(code) for code in codes).decode("utf-8"),
            "autoconnect": "no",
        }
        return self._ok()

    def _delete(self, name: str, _args: list[str]) -> CompletedProcess[str]:
        del self.profiles[name]
        self.active = {dev: active for dev, active in self.active.items() if active != name}
        return self._ok()

    def _modify(self, name: str, args: list[str]) -> CompletedProcess[str]:
        settings = dict(zip(args[::2], args[1::2], strict=True))
        profile = self.profiles[name]
        profile.update(settings)
        profile["autoconnect"] = settings.get("connection.autoconnect", profile["autoconnect"])
        if "connection.id" in settings:
            new_name = settings["connection.id"]
            self.profiles[new_name] = self.profiles.pop(name)
            self.active = {
                dev: new_name if active == name else active
                for dev, active in self.active.items()
            }
        return self._ok()

    def _up(self, name: str, args: list[str]) -> CompletedProcess[str]:
        device = args[args.index("ifname") + 1] if "ifname" in args else "wlan0"
        self.active.pop(device, None)
        if name in self.failing_up:
            return self._fail(
                "Error: Connection activation failed: Secrets were required, but not provided."
            )
        self.active[device] = name
        return self._ok()

    def _down(self, name: str, _args: list[str]) -> CompletedProcess[str]:
        self.active = {dev: active for dev, active in self.active.items() if active != name}
        return self._ok()

    def commands(self, verb: str) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["connection", verb]]
