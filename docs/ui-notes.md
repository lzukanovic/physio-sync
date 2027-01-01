# UI notes from using the prototypes

Observed by the operator during the 2026-12-31 capture. Requirements for Phase 4
unless stated otherwise.

| Seen in the prototypes | What this app must do | State on 2026-12-31 |
|---|---|---|
| Charts froze in a background tab, then replayed the backlog | Show current data at once when the tab becomes visible | Feed gives no backlog on reconnect; background tab not tested |
| No recording time | Always show elapsed time | Done on the capture page |
| Connect/disconnect buttons stayed wrong after a failed connection | Derive every control from server state, including after errors | Recording state done; device state does not exist yet |
| macOS shows the BITalino as disconnected until acquisition starts | Do not present "not connected" as a fault; distinguish ready, connecting, recording, lost | Open |
| Battery did not update during a recording | Refresh battery during capture, or show when it was read | Open; the adapter contract reads it only in `probe()` |
| After a socket reconnect the Stop button was disabled during a recording | Stop is always reachable while recording | Stop is never disabled except during a request |
| Device settings could be edited during a recording | Lock device settings while recording | Open |

Cancelling a take deletes it from this computer, but the recording made on the glasses
stays on their SD card (ADR 0017). The operator will expect it to be gone, so the cancel
confirmation must say that it is kept and where.

Also needed, from the same capture: show when a stream stalls or restarts. The Tobii
stream did both and neither the app nor the operator noticed.
