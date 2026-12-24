"""agent-company: run AI agents on several laptops like a small company.

base    paths, private files, process control
wire    keys, sealed messages, join codes
net     how laptops find the hub: LAN, tunnel, git rendezvous
hub     task store, state machine, HTTP server (manager laptop)
worker  journal, sync loop, agent runner (employee laptops)
ops     doctor and autostart
"""
