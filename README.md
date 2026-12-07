# Dropbox Large File Uploader

A GitHub Action that uploads one file of any size to Dropbox using a refresh token. It can write into the linked account's own folder, or straight into a team folder in a Dropbox team space, such as `/pipeline`, without going through anyone's personal folder first.

Version 3 is a rewrite. It is a composite action that runs a small Python script (standard library only), so it starts fast, works on Linux, Windows and macOS runners, and needs no Docker.

## What it does

1. Exchanges the refresh token for a short-lived access token and masks the token in the log.
2. In team mode, finds the account's root namespace and checks that the top-level folder of `dropbox_path` is an existing team folder that the account can edit.
3. Uploads the file in chunks with a Dropbox upload session. This is used for every file size, including empty files, so one step covers small and large builds.
4. Retries rate limits (HTTP 429, honoring `Retry-After`), Dropbox's "too many write operations" answers (HTTP 409), server errors (5xx) and network errors or timeouts, up to 5 attempts per request with exponential backoff. If a chunk reached Dropbox but the answer was lost, it continues from the offset Dropbox reports instead of failing.
5. Gets a new access token and carries on if the token expires during a long upload.
6. Checks the size and the Dropbox `content_hash` of the uploaded file against the local file. A mismatch fails the step.
7. Writes the final path, file id, size and content hash as step outputs.

## Usage: upload into a team folder

```yaml
- name: Upload build to Dropbox
  id: dropbox
  uses: thedefaultman/dropbox-large-file-uploader@v3.0.0
  with:
    app_key: ${{ secrets.DROPBOX_APP_KEY }}
    app_secret: ${{ secrets.DROPBOX_APP_SECRET }}
    refresh_token: ${{ secrets.DROPBOX_REFRESH_TOKEN }}
    namespace: team
    file_path: build.zip
    dropbox_path: /pipeline/MyProject/MyRepo/prod/MyRepo_build_2026-12-07_1.2.3.zip

- name: Show where it went
  run: echo "Uploaded to ${{ steps.dropbox.outputs.path_display }}"
```

## Usage: upload into your own folder (same as v2)

```yaml
- uses: thedefaultman/dropbox-large-file-uploader@v3.0.0
  with:
    app_key: ${{ secrets.DROPBOX_APP_KEY }}
    app_secret: ${{ secrets.DROPBOX_APP_SECRET }}
    refresh_token: ${{ secrets.DROPBOX_REFRESH_TOKEN }}
    file_path: build.zip
    dropbox_path: /your/path/on/dropbox/build.zip
```

## Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `app_key` | yes | | Dropbox app key. |
| `app_secret` | yes | | Dropbox app secret. |
| `refresh_token` | yes | | Refresh token for the Dropbox account that writes the file. |
| `file_path` | yes | | File to upload, relative to the workspace or absolute. |
| `dropbox_path` | yes | | Destination file path. Must start with `/` and must not end with `/`. |
| `namespace` | no | `home` | `home`: `dropbox_path` is inside the account's own folder (the v2 behaviour). `team`: `dropbox_path` is inside the team space root, where team folders live. |
| `root_namespace_id` | no | | Team mode only. The root namespace id of the Dropbox account behind `refresh_token`. On some teams every member has a different one, so do not hardcode it across repos: if the secret later moves to another account, every upload fails with HTTP 422. Leave it empty (recommended) to look it up with `users/get_current_account`. |
| `mode` | no | `add` | `add` never replaces an existing file. `overwrite` replaces it. |
| `autorename` | no | `true` | In `add` mode, if a different file already exists at `dropbox_path`, Dropbox adds a number to the new file's name, for example `name (1).ext`. The number is not fixed, so use the `path_display` output for the real name. If the existing file has the same contents, nothing new is written. With `false` the step fails instead. |
| `mute` | no | `false` | `true` stops Dropbox from notifying desktop clients about the new file. |
| `chunk_size_mb` | no | `64` | Chunk size in MiB. A multiple of 4 between 4 and 148. |

Booleans must be `true` or `false`.

## Outputs

| Output | Description |
| --- | --- |
| `path_display` | Final path of the file in Dropbox. It differs from `dropbox_path` when Dropbox renamed the file; the step also prints a warning in that case. |
| `id` | Dropbox file id, for example `id:a4ayc_80_OEAAAAAAAAAXw`. |
| `size` | File size in bytes as reported by Dropbox. |
| `content_hash` | Dropbox content hash of the file, already checked against the local file. |

## Team space: why `namespace: team` is needed

Dropbox teams that use team space have two different places that a path like `/pipeline` can point to:

* The account's own folder (its home namespace). This is where every API call goes by default. For a team member, this is the folder shown as `/Your Name` in the web app.
* The account's root namespace. On a team space this is where team folders such as `/pipeline` live, next to the account's own folder. On some teams every member has a different root namespace id, so the id belongs to the account behind the refresh token, not to the whole team.

An API call only sees the team folders at that root when it sends the header `Dropbox-API-Path-Root: {".tag": "root", "root": "<root_namespace_id>"}`. With `namespace: team`, this action reads the root namespace id from `users/get_current_account` (or from the `root_namespace_id` input) and sends that header on every call, the upload calls included. Paths are then relative to the team space root, so `/pipeline/...` is the team folder.

Changing only the path is not enough, and can be harmful. Without the header, `/pipeline/...` means `/Your Name/pipeline/...`. If that folder exists, the upload succeeds and lands in a private folder that the team never sees. If it does not exist, Dropbox creates it. Either way nothing fails, which is why the header is required.

Before uploading in team mode, the action also checks the top-level folder of `dropbox_path` (for example `/pipeline`) with `files/get_metadata`. The step stops with a clear message if the folder does not exist, is not a folder, is not a shared team folder, or is read-only for the account. Without this check a typo such as `/pipline/...` would create a new top-level folder in the team space. For the same reason, team mode does not accept a file directly at the team space root (`/build.zip`).

If the account is not on a team space, its root and home namespaces are the same, and `/pipeline/...` would mean a folder inside the account's own folder. Team mode then stops with an error instead of uploading there. An empty `namespace` value (for example from an unset variable) is also an error rather than a silent `home`.

### Dropbox app requirements

* The app must have **Full Dropbox** access. App-folder apps cannot reach the team space root.
* Scopes: `files.content.write` and `files.metadata.read`, plus `account_info.read` in team mode unless you set `root_namespace_id`.
* The account that authorized the app must be able to edit the team folder.

## Migrating from v2 and Lewuathe/dropbox-github-action

Many pipelines used two steps: this action for files over 150 MB and `Lewuathe/dropbox-github-action` for smaller files, chosen by a file size check. Version 3 handles every size, so replace both steps with one.

Before:

```yaml
- name: Check build file size
  run: |
    FILE_SIZE=$(stat -c%s "build.zip")
    echo "FILE_SIZE=${FILE_SIZE}" >> $GITHUB_ENV

- name: Dropbox Large File Uploader
  if: env.FILE_SIZE > 150000000
  uses: thedefaultman/dropbox-large-file-uploader@v2.3.5
  with:
    app_key: ${{ secrets.DROPBOX_APP_KEY }}
    app_secret: ${{ secrets.DROPBOX_APP_SECRET }}
    refresh_token: ${{ secrets.DROPBOX_REFRESH_TOKEN }}
    file_path: build.zip
    dropbox_path: /zogate_pipeline/${{ steps.set-dropbox-path.outputs.target_path }}

- name: Upload to Dropbox
  if: env.FILE_SIZE <= 150000000
  uses: Lewuathe/dropbox-github-action@v1
  with:
    dropbox-app-key: ${{ secrets.DROPBOX_APP_KEY }}
    dropbox-app-secret: ${{ secrets.DROPBOX_APP_SECRET }}
    dropbox-refresh-token: ${{ secrets.DROPBOX_REFRESH_TOKEN }}
    source-path: build.zip
    target-path: /zogate_pipeline/${{ steps.set-dropbox-path.outputs.target_path }}
```

After, writing straight into the team folder:

```yaml
- name: Upload build to Dropbox
  uses: thedefaultman/dropbox-large-file-uploader@v3.0.0
  with:
    app_key: ${{ secrets.DROPBOX_APP_KEY }}
    app_secret: ${{ secrets.DROPBOX_APP_SECRET }}
    refresh_token: ${{ secrets.DROPBOX_REFRESH_TOKEN }}
    namespace: team
    file_path: build.zip
    dropbox_path: /pipeline/${{ steps.set-dropbox-path.outputs.target_path }}
```

Notes:

* The v2 input names are unchanged. Without `namespace`, v3 behaves like v2 and writes into the account's own folder, so moving from `@v2.3.5` to `@v3.0.0` alone changes nothing about where files go.
* The "Check build file size" step can go, unless something else uses `FILE_SIZE`.
* The defaults (`mode: add`, `autorename: true`) match what v2 did.
* Python 3.8 or newer must be on the runner as `python3` or `python`. GitHub-hosted Linux, Windows and macOS runners have it.

## Logs and secrets

The access token is masked with `::add-mask::` as soon as it is issued. The app secret, refresh token and access tokens are removed from any error text before it is printed. Progress is printed after each chunk as `uploaded X / Y MiB`.

## Development

The tests run the script against a local mock of the Dropbox API (upload sessions with real offset checks and content hashes, team and home namespaces, and fault injection for 429, 5xx, dropped connections, timeouts and expired tokens). From the repository root:

```sh
python -m unittest -v tests/test_upload.py
```

`upload.py` reads a few environment variables that exist only for these tests (`DROPBOX_API_BASE`, `DROPBOX_CONTENT_BASE`, `DROPBOX_OAUTH_URL`, `DROPBOX_CHUNK_BYTES`, `DROPBOX_RETRY_BASE_SECONDS`, `DROPBOX_HTTP_TIMEOUT_SECONDS`). Do not set them in workflows.
