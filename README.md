# Talaria plugin for Hermes

The server side of Talaria's push notifications and inline file downloads: a Hermes Agent
plugin that notifies the Talaria Android app when a reply finishes, when Hermes needs an approval or
an answer, and when a scheduled task with `deliver: talaria` runs, even while the app is closed — and
lets Hermes share downloadable files inline via `MEDIA:<path>`.

## Install

```sh
hermes plugins install fpanizza1/talaria-hermes-plugin
hermes plugins enable talaria
hermes gateway restart
```

Then open Talaria once while it is connected to this Hermes. There is nothing to configure: no keys,
no tokens. (Talaria's Settings › Notifications has a button that asks Hermes to do all this itself.)

## How it works

- The app registers itself with its own Hermes at `POST /api/plugins/talaria/register`, behind
  Hermes' dashboard auth: a random install id, its FCM token and an AES-256 key it generated. They
  are kept in `<HERMES_HOME>/talaria/devices.json` (mode 600).
- Each push is zlib-compressed and sealed with AES-256-GCM under that phone's key, then POSTed to the
  Talaria relay, which forwards it to Firebase Cloud Messaging for that phone's token only. The relay
  and Google see ciphertext; the app drops anything that doesn't open with its key.
- `GET /api/plugins/talaria/devices` lists the registered phones; `POST /api/plugins/talaria/unregister`
  `{device}` removes one.
- `GET /api/plugins/talaria/file?path=...` streams an allowed regular file as an attachment for
  inline `MEDIA:<path>` chips in Talaria (behind Hermes' own auth, blocking secret paths like
  `~/.ssh` and `.env`). A `pre_llm_call` hook tells Hermes how to emit `MEDIA:<path>` in Talaria
  sessions.

## Optional settings (`~/.hermes/.env`)

| Variable | Meaning |
| --- | --- |
| `TALARIA_RELAY_URL` | A push relay of your own instead of the public Talaria relay |
| `TALARIA_PUSH_PLATFORMS` | Sessions whose finished replies push and receive file-send hints (comma-separated; default `tui`) |
| `TALARIA_FILE_ROOTS` | Optional comma-separated directories that `/file` downloads are restricted to |
| `TALARIA_FILE_MAX_MB` | Maximum file size in MB for `/file` downloads (default `256`, `0` for unlimited) |
