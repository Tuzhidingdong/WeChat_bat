# UCAS WebVPN heartbeat utility

This optional utility keeps a UCAS WebVPN session alive by polling the configured `getCurrentUser` endpoint.

It is separate from the WeChat draft pipeline. Its local config remains at `config/vpn_heartbeat.json` (gitignored), and its state remains under `data/runtime/vpn_heartbeat/` (gitignored).

Install the logon task with `Install_UCAS_WebVPN_Heartbeat_Task.ps1`; remove it with `Uninstall_UCAS_WebVPN_Heartbeat_Task.ps1`. The installer resolves the repository root from this folder and uses the local Python runtime configuration when available.
