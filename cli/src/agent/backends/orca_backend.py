#!/usr/bin/env python3
"""orca_backend.py — Orca Parallel Worktree Agent Workspace backend adapter.

Strictly lazy: probes :6768 without starting the 4G Electron/AppImage runtime.
Uses `cli/bin/orca-pixos` for CLI operations and wraps `orca serve` with cgroup limits.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent.backends.base import (
    BackendCapabilities,
    BackendStatus,
    SessionBackend,
    SessionHandle,
    http_probe,
    local_hostname,
    real_home,
    tcp_port_open,
    wrap_systemd_cgroup,
)


class OrcaBackend(SessionBackend):
    name = "orca"
    label = "Orca Worktree IDE"
    multi_host_model = "orca serve (:6768) + environment pairing codes"
    capabilities = BackendCapabilities(
        can_list=True,
        can_spawn=True,
        can_attach=True,
        can_read_output=False,
        can_send_input=False,
        can_stop=False,
        manages_worktrees=True,
        supports_remote_hosts=True,
        status_protocol="http_ws",
    )

    def _bin(self) -> Optional[str]:
        local_cli = self.root / "cli" / "bin" / "orca-pixos"
        if local_cli.is_file():
            return str(local_cli)
        return shutil.which("orca-pixos") or shutil.which("orca")

    def _port(self) -> int:
        return 6768

    def probe(self, host: Optional[str] = None) -> BackendStatus:
        exe = self._bin()
        port = self._port()
        cpu_q, ram_l = self.resource_limits()
        installed = bool(exe)
        running = tcp_port_open("127.0.0.1", port) if installed and not host else False
        health = http_probe(f"http://127.0.0.1:{port}") if running else "unreachable"
        healthy = health in ("healthy", "auth-gated")
        detail = (
            f"runtime {health} on :{port}"
            if running
            else ("installed, runtime stopped (lazy — 4G cap)" if installed else "not installed")
        )
        return BackendStatus(
            name=self.name,
            label=self.label,
            installed=installed,
            running=running,
            healthy=healthy,
            host=host or local_hostname(),
            preferred_host=self.preferred_host(),
            endpoint=f"http://127.0.0.1:{port}",
            ram_limit=ram_l,
            cpu_quota=cpu_q,
            session_count=0 if running else None,
            multi_host_model=self.multi_host_model,
            detail=detail,
            capabilities=self.capabilities,
        )

    def list_sessions(self, host: Optional[str] = None) -> List[SessionHandle]:
        # Strictly lazy: never boot Orca runtime to list sessions
        if not tcp_port_open("127.0.0.1", self._port()):
            return []
        return []

    def spawn(
        self,
        *,
        prompt: str = "",
        harness: str = "",
        cwd: str = "",
        name: str = "",
        host: Optional[str] = None,
        env: Optional[Dict[str, str]] = None,
        dry_run: bool = False,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        exe = self._bin()
        if not exe:
            return {"ok": False, "backend": self.name, "error": "orca-pixos not installed"}
        cmd = [exe, "open"]
        if cwd:
            cmd.append(cwd)
        if dry_run:
            return {"ok": True, "backend": self.name, "dry_run": True, "cmd": cmd}
        merged_env = os.environ.copy()
        merged_env["HOME"] = str(real_home())
        merged_env.setdefault("ANTHROPIC_BASE_URL", "http://127.0.0.1:8400/v1")
        if env:
            merged_env.update(env)
        subprocess.Popen(cmd, env=merged_env, start_new_session=True)
        return {"ok": True, "backend": self.name, "cmd": cmd}

    def attach_cmd(self, session_id: str, host: Optional[str] = None) -> Optional[List[str]]:
        if tcp_port_open("127.0.0.1", self._port()):
            return ["xdg-open", f"http://127.0.0.1:{self._port()}"]
        exe = self._bin()
        return [exe, "open"] if exe else None

    def start_daemon_cmd(self) -> Optional[List[str]]:
        exe = self._bin()
        if not exe:
            return None
        cpu_q, ram_l = self.resource_limits()
        return wrap_systemd_cgroup(
            [exe, "serve", "--bind", "0.0.0.0", "--mobile-pairing"],
            unit_name="pixos-orca-serve",
            cpu_quota=cpu_q,
            ram_limit=ram_l,
        )

    def stop_daemon_cmd(self) -> Optional[List[str]]:
        return ["systemctl", "--user", "stop", "pixos-orca-serve"]
