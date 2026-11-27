# Sandbox

Sandbox applies filesystem, network, and process capabilities. CoreTools
and Jobs use its Bubblewrap-backed executor when Sandbox is active. It also
contributes policy status and context from the same owner. Child capabilities
are bounded by the effective parent policy. `request_sandbox_access` asks
for one resource through Permissions. The next sandboxed execution consumes
a one-use grant. Main-thread session grants update Sandbox session settings.
Child-thread grants remain live until the thread unloads or closes.
A process retains its launch mounts until it exits. See
`XBotv2/sandbox/doc/configuration.md` for configuration.
