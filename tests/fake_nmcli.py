"""A small in-memory stand-in for nmcli, used to test command sequences."""

from __future__ import annotations

from subprocess import CompletedProcess


class FakeNmcli:
    def __init__(
        self,
        connections: set[str] | None = None,
        *,
        wifi_devices: tuple[str, ...] = ("wlan0",),
        failing_up: set[str] | None = None,
        connectivity: str = "connected",
    ) -> None:
        self.connections = set(connections or set())
        self.wifi_devices = wifi_devices
        self.failing_up = set(failing_up or set())
        self.connectivity = connectivity
        self.calls: list[list[str]] = []

    def __call__(self, command: list[str], **_: object) -> CompletedProcess[str]:
        args = command[1:]
        self.calls.append(args)
        return self._handle(args)

    def _ok(self, stdout: str = "") -> CompletedProcess[str]:
        return CompletedProcess(["nmcli"], 0, stdout=stdout, stderr="")

    def _fail(self, stderr: str) -> CompletedProcess[str]:
        return CompletedProcess(["nmcli"], 4, stdout="", stderr=stderr)

    def _handle(self, args: list[str]) -> CompletedProcess[str]:
        if args[:4] == ["-t", "-f", "NAME", "connection"]:
            return self._ok("\n".join(sorted(self.connections)))
        if args[:4] == ["-t", "-f", "NAME,TYPE", "connection"]:
            return self._ok("")
        if args[:3] == ["-t", "-f", "DEVICE,TYPE"]:
            return self._ok("\n".join(f"{name}:wifi" for name in self.wifi_devices))
        if "device" in args and "status" in args:
            return self._ok("")
        if args[:4] == ["-t", "-g", "STATE", "general"]:
            return self._ok(self.connectivity)
        if args[:2] == ["connection", "add"]:
            self.connections.add(args[args.index("con-name") + 1])
            return self._ok()
        if args[:2] == ["connection", "delete"]:
            self.connections.discard(args[2])
            return self._ok()
        if args[:2] == ["connection", "modify"]:
            name = args[2]
            if name not in self.connections:
                return self._fail(f"Error: unknown connection '{name}'.")
            if "connection.id" in args:
                self.connections.discard(name)
                self.connections.add(args[args.index("connection.id") + 1])
            return self._ok()
        if args[:2] == ["connection", "up"]:
            if args[2] in self.failing_up:
                return self._fail("Error: Connection activation failed: Secrets were required, but not provided.")
            return self._ok()
        if args[:2] == ["connection", "down"]:
            return self._ok()
        return self._ok()

    def commands(self, verb: str) -> list[list[str]]:
        return [call for call in self.calls if call[:2] == ["connection", verb]]
