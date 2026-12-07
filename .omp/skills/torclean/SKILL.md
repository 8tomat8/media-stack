---
name: torclean
description: Use when the user asks to clean up torrents or leftover download files on the NAS media stack — unregistered torrents, duplicate cross-seeds, TV and movie files nobody seeds that need a registered replacement, files under /data/downloads that no torrent uses — or invokes /skill:torclean. Lists first; changes nothing before the user's go on the listing.
---

# torclean

Lists, then waits for the user's go, then runs exactly what the go covers. Every decision is made by the tool; this file only says which of its commands to run and what to tell the user.

## 1. Where and what

- Run on the NAS, as `8tomat8`.
- `T` means `python3 -B <skill directory>/bin/torclean.py`. The skill directory is the directory of this `SKILL.md`: the `[Skill directory: …]` line when the skill was invoked, else the directory `skill://torclean` resolves to.
- Run only the commands written in this file, exactly as written. `OUT`, `SHA` and every `KEY` are copied from the tool's output: `OUT` from the `out=` line, `SHA` from the last `sha256=` line, a `KEY` from the first column of `variants.txt` or `leftovers.txt`. Never make one up, and never type a file name into a command.
- What it does: it drops unregistered torrents whose files registered torrents already seed (duplicates), replaces files nobody seeds with a registered variant, and removes files under `/data/downloads` that no torrent uses (leftovers).
- What it does not do:
  - It searches replacements for TV episodes (through Sonarr) and movies (through Radarr) only, and only for a file that has one library name. Any other file — outside both libraries, or with several library names, or whose torrent is saved inside the library — is listed as "not searched", with the reason, and is always kept.
  - For a file with other files beside it in its library folder (a subtitle, an `.nfo`) it imports nothing: it accepts only a hardlink reseed of the same file, and the listing says so when none was selected.
  - A file whose torrent also holds a file that cannot be replaced is listed as "blocked": the file stays, and the listing says for each torrent entry whether it stays or is removed.

## 2. Standing choices

The user's recorded answers, as `scan` flags. Change this line only on the user's word.

```
SCAN_FLAGS=
```

`$SCAN_FLAGS` in a command below stands for the flags on that line, typed as they are written there; today there are none.

## 3. Start

```
T status
```

- `running=1`: a finish is at work in another session. Tell the user so, with its `out=` and `pid=` lines, and stop.
- Each `finish=` line it printed: run it, in the order printed, one at a time, as

  ```
  T <that finish= line>
  ```

  Each is one short pass; the earlier go covers it. Relay its count lines. Exit 1: relay the `failed` line and the `log=` line, then go on with the next `finish=` line and with the scan — what that run still owns is left out of the new listing.
- Then:

  ```
  T scan $SCAN_FLAGS
  ```

  It inventories qBittorrent, searches for releases, fetches torrent metainfo files, writes the listing into a new `OUT`, and ends with a dry run of `apply` against the live client — no separate dry run is needed before the go. Release searches run only for what the listing has: one Sonarr search per season that has a supported TV file nobody seeds, one Radarr search per movie that has such a file; with no such file there is no search in that app. These searches and fetches are its only effect outside its own directory. Exit 1: relay the one stderr line and stop.

## 4. Show

- The scan prints, in this order: the dry run's `skipped` lines, if any, its count lines, `run=` and `log=`; the summary block; then `out=`, `report=`, `approval=`, `variants=`, `leftovers=`, `searches=`, `fetches=`, `replan=` and a second `sha256=` line with the same value.
- Relay each dry-run `skipped` line exactly as printed, before the go (§ 11 gives its sentence).
- Relay the summary block exactly as printed — from `unregistered torrents found:` to the first `sha256=` line — and the `report=` line. Never retype or recompute a number.
- The disk numbers (`disk (estimate): …`) are estimates from scan time; say so. What a run actually frees is reported by `finish`.
- A line `in work by an earlier run, left out: <n> torrents, <m> files` means those torrents and files belong to an unfinished earlier run: they are not in this listing, and that run's own `finish` handles them.

## 5. Changes before the go

Never compose flags and never type a file name: every command here starts from a line the tool printed, and appends at most one flag and a 12-hex key. The printed lines are already shell-quoted: paste them unchanged after `T`.

- Keep a leftover entry: show the file the `leftovers=` line names; the entry's first column is its `KEY`. Then

  ```
  T <the last replan= line> --keep-leftover KEY
  ```

- Another variant for a file: show the file the `variants=` line names, whole; the user picks a `KEY` from it. By that line's last column, `pick:`:
  - `fetch first`:

    ```
    T variants --out OUT --fetch KEY
    ```

    then ALWAYS

    ```
    T <the next= line it printed>
    ```

  - `ready`:

    ```
    T <the last replan= line> --pick KEY
    ```

  - `no — …`: relay that line; run nothing.
- Episode release or season bundle — TV files only. This is a new scan; the old `OUT` is abandoned. For bundles:

  ```
  T scan $SCAN_FLAGS --variant-kind pack
  ```

  and back to one release per episode:

  ```
  T scan $SCAN_FLAGS --variant-kind episode
  ```

- Every `plan` (a `replan=` or `next=` line) and every scan prints a new `SHA`, a new approval file and a new `replan=` line: show it as in § 4 and ask the go again (§ 6). To undo a change, start again at § 3.

## 6. Go picker

Fixed shape; only an explicitly selected `approve` counts.

- Directly above the `ask` call stands the summary block (§ 4).
- The form shows the file the `approval=` line names, whole, in one `<pre>` — every line of it, its closing `this go covers:` lines included. Every `<`, `>` and `&` in it is written as `&lt;`, `&gt;`, `&amp;`. If it cannot be shown whole, there is no picker and nothing runs.
- `SHA` is the `sha256=` line of the last `plan` or `scan`, and must equal line 1 of `approval.txt`; otherwise there is no picker.
- Exactly one radio group, `torclean_go`, with two options:
  - `approve` — "Approve — run `apply --out <OUT> --sha256 <SHA> --execute` once; then `finish --out <OUT> --sha256 <SHA> --execute --wait` until nothing is pending; in a later session the same `finish` without `--wait`, one pass, when `status` prints it"
  - `hold` (preselected) — "Hold — change nothing"

  In the form, `<OUT>` and `<SHA>` are written as the values of the `out=` and `sha256=` lines.
- Only an explicitly selected `approve` authorizes those commands. `timedOut`, cancel, custom input or a chat reply authorize nothing. A new manifest (a new `SHA`) needs a new picker.
- One exception, for the crew run of the torclean project that built this skill and nothing else: there the coordinator's phase gate takes the picker's place — the user's own go, given on `approval.txt` shown whole and naming the `SHA`, which that coordinator relays. Every other run, a later run by any session or coordinator included, asks the user this picker.

## 7. Apply

```
T apply --out OUT --sha256 SHA
```

The dry-run. Relay each `skipped` line.

```
T apply --out OUT --sha256 SHA --execute
```

Once per go. It takes about 3 s per leftover: start it as a background job (in omp: `bash` with `async: true` and `timeout: 0`) and wait for it to end; its end wakes the session.

Exit 1: relay the one stderr line or the `failed` line, the count lines and the `log=` line; stop. Never run `apply --execute` again on the same go.

## 8. Finish

Only when `apply` printed a `finish=` line: start

```
T <that finish= line>
```

as a background job with no time limit (in omp: `bash` with `async: true` and `timeout: 0`) and end the turn; its end wakes the session.

- It waits by itself until every download is complete and registered, or 12 hours.
- It ends with `pending=` above 0: relay the count lines. The next `T status` prints the run again — no one has to keep a command.
- Exit 1: relay the one stderr line or the `failed` line, any `old file kept at …` or `old file not found at …` line, and the `log=` line; stop. Never start it a second time in the same turn.

## 9. Report

Relay the count lines, `pruned_dirs=`, `post_state=`, `pending=` and the `log=` line as printed. A pending file is not replaced yet — say so.

## 10. Never

- No POST, `curl`, `rm`, `mv`, `ln` or `docker` by hand.
- No Sonarr, Radarr or qBittorrent change by hand.
- No edit of any file in `OUT` or of the lock file.
- No other sha256 than the last `sha256=` line.
- No Git.
- No second `apply --execute` per go.
- No shortened approval file.

## 11. Reasons

Tell the user, in one sentence each, what the words of a line mean. None of these sentences asks for an action of yours. Lines read `skipped <kind> <target> <reason>`, `failed <kind> <target> <reason>` or `pending <kind> <target> <reason>`; `<kind>` is `row` (a torrent entry), `variant`, `leftover` or `file`.

Search values (summary, listing, `variants.txt`):

| value | sentence |
|---|---|
| `selected` | A registered replacement was chosen for this file, and every torrent that holds it is replaced. |
| `exhausted` | It was searched; no tracker lists a release of it at the old resolution with a seeder. |
| `not-fetched` | Releases exist, but none of those fetched could be used; the others were not fetched. |
| `no-import` | No hardlink reseed of the same file was selected, and nothing will be imported because of the other files in its library folder; when the listing shows candidates that were not fetched, one of them can be compared by its key from `variants.txt`. Never say that no tracker has the file. |
| `blocked` | A replacement exists, but the file stays: name the torrent and the file that keep it from being used, as the listing gives them, and relay the listing's own lines on each torrent entry. Never say "kept" of a torrent, or "without a torrent" of a file, on your own. |
| `unsupported` | It was not searched; the reason follows. |
| `not searched: neither a Sonarr episode nor a Radarr movie` | Neither library lists the file, so no replacement is searched; it is kept. |
| `not searched: it has <n> library names` | The file has several names in the libraries, so it is not searched; it is kept. |
| `not searched: its torrent is saved inside the library` | There is no separate download copy to keep during a swap, so it is not searched; it is kept. |

Stage 1 (`apply`), rows:

| reason | sentence |
|---|---|
| `gone` | The torrent is no longer in qBittorrent. |
| `stopped` | The torrent was stopped since the listing; it is left alone. |
| `registered again` | Its tracker knows the torrent again; it is left alone. |
| `evidence changed` | The tracker message that made it unregistered changed; it is left alone. |
| `file changed` | One of its files changed on disk since the listing; it is left alone. |
| `decision changed` | Seeding changed since the listing, so the listing's decision no longer holds; it is left alone. |
| `variant not applied` | Its replacement was not added, so the entry is not replaced. |
| `failed:still in the client after delete` / `failed:file gone after delete: …` / `failed:<message>` | Removing the entry did not work as checked; the message says what. |

Stage 1, variants:

| reason | sentence |
|---|---|
| `artifact changed` | The fetched torrent file no longer matches the listing; it is not added. |
| `already in client` | That torrent is already in qBittorrent; it is not added or touched. |
| `destination exists` | Its download folder already exists or is in use; it is not added. |
| `source changed` | A file it would reseed changed on disk; it is not added. |
| `no space` | There is not enough free space for the download; it is not added. |
| `not usable` | The torrent in qBittorrent it would reuse is no longer complete and registered as listed. |
| `row drifted:<hash>:<reason>` | A torrent it replaces changed since the listing (the reason is a row reason above); it is not added. |
| `no row to replace` | None of the torrents it replaces can be replaced; it is not added. |
| `failed:<message>` | Adding it failed with that message; the run removed what it had added. |

Stage 1, leftovers:

| reason | sentence |
|---|---|
| `ownership unknown` | qBittorrent did not say completely which files its torrents use, so nothing is removed. |
| `gone` | The file is already gone. |
| `outside downloads` | Its folder now leads outside `/data/downloads`; it is not removed. |
| `not a regular file` | It is no longer a plain file; it is not removed. |
| `file changed` | It changed since the listing; it is not removed. |
| `in use` | A torrent uses that path now; it is not removed. |
| `last link` | The other name that kept its data is gone, so removing this one would delete the data; it is not removed. |
| `link count changed` | Another name of the data appeared since the listing; it is not removed. |
| `freed row not dropped` | The torrent entry whose removal made it a leftover was not removed; it stays. |
| `failed:still on disk` / `failed:no survivor holds the data` / `failed:<message>` | Removing it did not work as checked; the message says what. |

Stage 2 (`finish`):

| reason | sentence |
|---|---|
| `pending:downloading` | The replacement is still downloading. The user can give that download up by removing it in qBittorrent, after which the file is listed again. |
| `pending:not registered` | The replacement is not registered with its tracker yet; the run waits for it. |
| `pending:import running` | An import of that file is running in Sonarr or Radarr, and the run waits for it. |
| `pending:import unresolved` | The import of that file could not be confirmed; it is not sent again, and the file stays with that run. |
| `pending:rows` | The file is replaced, but one of its old torrent entries is still waiting to be removed. |
| `pending:old name:<reason>` | The replacement is in place, but an old name of the file could not be removed yet (the reason is a leftover reason above); the next pass tries again. |
| `pending` (a row count) | The entry is removed once the replacement of each of its files is ready. |
| `failed:import:destination` | The import ended and put the file somewhere else in the library; the old file is kept. |
| `failed:import:verify` / `failed:import:<status>` | The import ended, but Sonarr or Radarr does not list the new file where it belongs; when the run printed `old file kept at …` or `old file not found at …`, that line says where the old file is. |
| `failed:import moved the file` | The import moved the replacement's file instead of linking it; the tool put a link back, and the run stopped. |
| `failed:import mapping` | Sonarr or Radarr did not match the replacement's file to exactly this episode or movie; nothing was imported. |
| `skipped:extra files` / `skipped:companion files` | The import was not sent, because Sonarr or Radarr would have written or removed other files with it; the old file is kept. |
| `skipped:library name in use` | A torrent, or another import that is still open, holds that library name; the old file is kept. |
| `skipped:library destination exists` | Another file already has the new file's name in the library folder; the old file is kept. |
| `skipped:no kept copy` | No download copy of the old file is left to keep during the import; the old file is kept. |
| `skipped:old file changed` | The old file changed since the listing; it is kept. |
| `skipped:library changed` | The old file's place in the library changed since the listing; it is kept. |
| `skipped:destination changed` | Sonarr's or Radarr's naming or folder for it changed since the listing; it is kept. |
| `skipped:now seeded` | Another registered torrent seeds the old file now; it is kept. |
| `skipped:successor gone` | The replacement torrent is no longer in qBittorrent; the old file is kept, and the file is listed again by the next scan. |
| `skipped:successor layout changed` | The replacement torrent's folder or files differ from the listing; the old file is kept. |
| `skipped:row drifted:<hash>:<reason>` | A torrent of the old file changed since the listing (the reason is a row reason above); the old file is kept. |
| `skipped:variant not applied` / `skipped:row not deferred` / `skipped:not open` | This run never took the file over in stage 1; nothing is done for it. |
| `skipped:closed:<reason>` | This run gave the file up earlier for that reason; it is never worked on again by this run. |
| `skipped:file closed` | The entry stays, because a file it holds was given up by this run. |
| `skipped:row not dropped` | The replacement is ready, but an old torrent entry of the file was not removed; the old names stay. |
| `not-attempted` | The run stopped at an earlier failure before it reached this one; nothing was done to it. |

A row reason from stage 1 can also appear in stage 2 for a torrent entry, with the same sentence.
