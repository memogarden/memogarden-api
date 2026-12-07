# memogarden-api systemd user units

Tracked units for api-owned periodic jobs. Install pattern (house style,
per `~/sysinfo/PROTOCOLS.md`):

```bash
cp memogarden-span-sweep.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now memogarden-span-sweep.timer
```

## memogarden-span-sweep.{service,timer}

Backfills §15 artifact span sets for live artifacts whose current content
version has no `ok` set — never-chunked (`none`: in-process producers like
the docling drain bypass the `/mg` maybe_sync hook; issue #24) or parked
(`pending`: a failed sync with no retry path). Reuses the `sync_spans`
bridge verbatim (idempotent), flock single-instance, wall-budgeted
(`SPAN_SWEEP_BUDGET_S`, default 300s), resumes across ticks. Always exits 0.

```bash
journalctl --user -u memogarden-span-sweep -f   # runbook
systemctl --user start memogarden-span-sweep    # manual tick
```

The artifact-handler socket unit activates on demand (cold start ~300ms;
chunking is ms-fast), so the sweep needs no handler service pin.
