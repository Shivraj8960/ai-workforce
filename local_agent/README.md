# NEX AI Local Agent

Initial protocol foundation (0.1.0).

## Current capabilities

- Linux, Windows and macOS platform identification.
- Persistent non-secret device UUID.
- WebSocket connection using a dedicated device bearer token.
- TLS required for remote WebSocket connections.
- Reconnect with exponential backoff and jitter.
- WebSocket heartbeat and application-level ping/pong.
- Strict JSON message size and type validation.

## Not implemented yet

- Device pairing and token issuance.
- Backend WebSocket endpoint.
- Credential rotation and revocation.
- Screen capture and desktop actions.
- Remote command execution.

The device token must be supplied through `NEX_AGENT_DEVICE_TOKEN`.
Do not put customer JWTs or the global NEX API key in this variable.
