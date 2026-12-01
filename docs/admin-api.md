# Admin API

The daemon serves the admin API over HTTP on a Unix socket,
`$DAGENT_HOME/run/admin.sock` (mode 0600). Set `DAGENT_ADMIN_ADDR=127.0.0.1:8768` to
also listen on loopback TCP, for example behind `ssh -L`.

Every request needs `Authorization: Bearer <token>` with the token from
`$DAGENT_HOME/secrets/admin_token`. It is separate from the tool-signing key: holding it
does not let anyone mint worker tokens.

```sh
curl --unix-socket ~/.local/state/discord-agent/run/admin.sock \
  -H "Authorization: Bearer $(cat ~/.local/state/discord-agent/secrets/admin_token)" \
  http://localhost/v1/status
```

## Conventions

- Versioned paths (`/v1`); new fields may appear in responses, so clients must ignore
  unknown ones. Breaking changes would get `/v2`.
- Errors are [RFC 9457](https://www.rfc-editor.org/rfc/rfc9457) problem documents with a
  stable `code` (`unauthorized`, `forbidden`, `not_found`, `invalid`, `conflict`, …).
- `PATCH /v1/guilds/{id}/config` merges a JSON object into the server's runtime
  settings; send `If-Match: <config_version>` to fail with `412 conflict` if it changed.
- `GET /v1/events` is a Server-Sent Events stream of `workers`, `sessions`, `jobs`,
  `audit`, `usage`, `policy`, `guilds` and `drafts` events. Each event's id is a
  sequence number; reconnect with `Last-Event-ID` to resume without gaps.

## Resources

The full document is `api/openapi.v1.json`, generated from the code
(`discord-agent openapi`); CI fails when it is out of date.

| Area | Endpoints |
|---|---|
| status | `GET /v1/health`, `GET /v1/status` |
| servers | `GET /v1/guilds`, `GET /v1/guilds/{id}`, `/effective`, `/channels`, `POST …/register`, `…/block`, `…/unblock`, `…/leave`, `PATCH …/config` |
| policy | `GET /v1/policy`, `POST /v1/policy/validate`, `POST /v1/policy/reload` |
| conversations | `GET /v1/sessions`, `GET /v1/sessions/{id}`, `POST …/abort`, `…/release`, `GET /v1/workers` |
| schedules | `GET/POST /v1/jobs`, `GET/DELETE /v1/jobs/{id}`, `POST …/pause`, `…/resume`, `…/run`, `GET …/runs` |
| content | `GET /v1/drafts`, `POST /v1/drafts/{id}/reject`, `GET /v1/memory`, `DELETE /v1/memory/{id}` |
| reports | `GET /v1/usage`, `GET /v1/audit` |
| models | `GET /v1/models`, `PUT/DELETE /v1/models/{tier}/{profile}` |
| config | `GET /v1/plugins` |
| events | `GET /v1/events` |

Discord admin commands (`/agent`, `/model`, `/schedule`) call the same service layer,
with the member's permissions instead of the owner token.
