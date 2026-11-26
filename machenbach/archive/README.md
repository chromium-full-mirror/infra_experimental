# Archiving V8 roll branches and tags

V8 accumulates refs for every roll:

| Kind (`--kind`) | Refs | Created by |
|---|---|---|
| `roll-branches` | `refs/heads/X.Y.Z` | auto-roller |
| `roll-tags` | `refs/tags/X.Y.Z` | auto-roller |
| `pgo-tags` | `refs/tags/X.Y.Z-pgo` | PGO builder |

That adds up to tens of thousands of refs, which slows down the git server (see
b/42203715 and b/590780991). [archive_refs.py](archive_refs.py) deletes old
refs of these kinds **without losing any objects**: before a ref is deleted,
its target commit becomes a parent of a commit on the archive ref
`refs/heads/ignore/foo`, so it stays reachable forever.

Release tags (`refs/tags/X.Y.Z.W` and `refs/tags/X.Y.Z.W-pgo`), `lkgr` tags,
and all other refs can never be selected. Embedders depend on release tags, and
there aren't many of them.

## How it works

`archive_refs.py archive` does the following:

1.  Lists the remote refs with `git ls-remote` and selects refs of the given
    kinds. As a safety check, it refuses to select milestones that `plan` would
    keep (see below).
2.  Fetches the archive ref and the selected refs into a private local
    namespace (`refs/archive-refs/*`) of the given checkout. These fetched
    values are what gets archived. The working tree, `HEAD`, and other refs of
    the checkout aren't touched. The namespace is removed at the end. If a ref
    points to something other than a commit, for example an annotated tag
    object, the script stops, because a tag object can't be preserved as a
    parent. All V8 tags are lightweight today.
3.  Creates a chain of commits on top of the current archive tip, locally. Every
    selected ref is listed as `<sha> <ref>` in an archive commit message, which
    keeps the ref-to-commit mapping (also for tags) and makes restoring easy.
    Refs already listed with the same commit are skipped. Each commit has the
    previous archive tip as its first parent. Targets that the archive can't
    reach yet become additional parents, at most 50 per commit
    (`--parents-per-commit`). Targets that are already reachable, e.g. tags of
    roll branches archived earlier or commits archived by the old script, are
    only listed. Refs that point to the same commit, like a roll branch and its
    two tags, share a parent. A commit lists at most 1000 refs. The tree never
    changes (it's the README of `ignore/foo`).
4.  Checks locally that every fetched target and the old archive tip are
    reachable from the new tip, and that every fetched ref is listed.
5.  Shows a summary and asks for confirmation. `--dry-run` stops here.
6.  Pushes the new tip to `refs/heads/ignore/foo`. This is a normal fast-forward
    push, never a force push, so it fails if somebody else updated the archive
    ref in the meantime. Then it fetches the archive ref again to check that
    the push landed.
7.  Deletes the refs in batches of 100 (`--delete-batch-size`). Each deletion
    uses `--force-with-lease=<ref>:<archived sha>`, so a ref that has moved
    since step 2 is rejected, not deleted. If an entire batch is rejected for
    another reason, e.g. a missing permission, the script stops instead of
    sending the remaining batches. It reports the refs it couldn't delete and
    how many it skipped.

All fetches use `--refmap= --no-write-fetch-head`, so fetching doesn't create
or update remote-tracking refs (`refs/remotes/...`) or `FETCH_HEAD` in the
checkout. As usual for `git push`, pushing updates the remote-tracking ref of
the archive ref and removes those of deleted refs, if they exist.

Every push passes `-o push-justification=b/42203715`. You can change this with
`--push-justification`. If the checkout already sets a `push-justification` in
`push.pushOption`, the script uses that instead. Pass
`--push-justification ''` to send no push option at all.

Running the script again is safe at any point. If it stops after step 6, a
second run doesn't create any new commits and only deletes the refs. If a ref
moved, a second run archives its new target.

## Required access

As of 2026-11-26, based on `refs/meta/config` of `v8/v8` (inherits from `v8`,
which inherits from `All-Projects`). To check the current ACLs:

```sh
git fetch https://chromium.googlesource.com/v8/v8 refs/meta/config
git show FETCH_HEAD:project.config
```

| Step | What you need |
|---|---|
| `plan`, `archive --dry-run` | Nothing; anonymous read access is enough. |
| Push to `refs/heads/ignore/foo` | `Push` on `refs/heads/ignore/foo` (the `refs/heads/*` grant goes to `v8-autoroll`) **and** `Push Merge Commit` on `refs/heads/ignore/foo` (granted to `v8-autoroll`). In practice, you need to be in `v8-autoroll`. |
| Delete `refs/heads/X.Y.Z` with `git push` | `Delete Reference`, or `Push` with the force option, on these refs. **Right now nobody has this.** `v8-autoroll` only has non-force `Push` on `refs/heads/*`. |
| Delete `refs/tags/X.Y.Z[-pgo]` with `git push` | `Delete Reference`, or `Push` with the force option, on these refs. **Right now nobody has this.** `cria/project-v8-committers`, `v8-autoroll`, and `v8-ci-pgo-builder` only have non-force `Push` on `refs/tags/*`. |
| Commit identity | The committer email from `git config user.email` in the checkout has to be an email of your Gerrit account. If it isn't, you need `Forge Committer`, which `cria/project-v8-committers` and `v8-autoroll` have on `refs/heads/*`. You also need a signed CLA (`requireContributorAgreement`). |

Being a project owner (`cria/project-v8-admins` owns `refs/*`) doesn't allow
deleting refs with `git push`, but it does allow editing the ACL.

Recommended setup for a run:

1.  Get added to `v8-autoroll`. Otherwise, ask a project owner to temporarily
    grant you **both** `push` and `pushMerge` on `refs/heads/ignore/foo`: only
    `v8-autoroll` has `push` on `refs/heads/*`, and `pushMerge` alone isn't
    enough.
2.  Ask a project owner (`cria/project-v8-admins`) to temporarily add narrowly
    scoped delete grants for the kinds you want to archive. On Git-on-Borg,
    rules have to name a group (`group <name>`) that is listed in the
    `groups` file of `refs/meta/config`; grants to individual users aren't
    supported. Use an existing group you're a member of, e.g.:

    ```ini
    [access "^refs/heads/[0-9]+[.][0-9]+[.][0-9]+"]
      delete = group v8-autoroll
    [access "^refs/tags/[0-9]+[.][0-9]+[.][0-9]+(-pgo)?"]
      delete = group v8-autoroll
    ```

    or `group cria/project-v8-admins`. Prefer `delete` over `push = +force`,
    which would also allow rewriting the refs. The tag pattern doesn't match
    release tags (`X.Y.Z.W`).
3.  Remove the temporary grants after the run.

The checkout's remote (`--remote`, default `origin`) has to be authenticated
for pushing, e.g. `sso://chromium/v8/v8.git` or `https://` with
`.gitcookies`.

The order of steps keeps a missing permission harmless. If the archive push is
rejected, the script deletes nothing. If deletion is rejected, the refs stay in
place and their targets are already archived, so you can re-run once you have
access.

## Usage

```sh
# 1. Choose what to archive (live, or offline via a downloaded refs listing:
#    https://chromium.googlesource.com/v8/v8/+refs?format=text).
./archive_refs.py plan
./archive_refs.py plan --refs-file refs.txt

# 2. Dry run: fetches and builds the archive commits locally, pushes nothing.
./archive_refs.py archive --checkout ~/v8/v8 --kind all --before 15.0 --dry-run

# 3. Optional trial with a few refs.
./archive_refs.py archive --checkout ~/v8/v8 --kind all --before 15.0 --limit 20

# 4. The real thing.
./archive_refs.py archive --checkout ~/v8/v8 --kind all --before 15.0
```

`--kind` defaults to `roll-branches` for `archive`. You can pass `all` or a
comma-separated list instead. You can select refs with `--before X.Y`,
`--milestone X.Y` (repeatable), full ref names (`refs/tags/X.Y.Z-pgo`), or
versions (`X.Y.Z`, which selects that version's refs of every chosen kind).

### How `plan` chooses

`plan` and the safety check in `archive` always keep the refs of:

*   every V8 milestone of an active Chrome milestone according to
    [chromiumdash](https://chromiumdash.appspot.com/fetch_milestones?only_active=true).
    This includes the LTS milestone, which is older than what the channel refs
    point to. If chromiumdash can't be reached, the script stops. When you're
    offline, pass the active milestones by hand with `--active-milestone X.Y`,
    repeated for each one.
*   the newest `--keep` milestones (default 6).
*   every milestone that `refs/heads/beta`, `refs/heads/stable`, or
    `refs/heads/extended` currently points to. This is an extra safeguard. The
    milestone is derived from other refs at the same commit (tags,
    `refs/branch-heads/X.Y`, `refs/heads/X.Y-lkgr`). `refs/heads/canary` is
    ignored because it's stale in V8. If the milestone of a channel ref can't
    be determined, `plan` prints a warning and `archive` refuses to run unless
    you pass `--skip-safety-check`.

The oldest kept milestone is the cutoff. Every newer milestone is kept as well,
and every older milestone is suggested for archiving.

## Restoring a ref

Find the archive commit that lists the ref, then push the listed commit:

```sh
git fetch origin refs/heads/ignore/foo
git log --first-parent FETCH_HEAD --format=%B | grep ' refs/tags/12\.3\.45$'
git push origin <sha>:refs/tags/12.3.45
```

Archives created by the old script only list the branch names, without their
commits. Refs whose commits the old script archived are still listed with
their commit when this script deletes them.

## Testing

```sh
python3 archive_refs_test.py
```

The tests use local bare repositories to stand in for the remote, with a hook
that records push options and can reject deletions. They cover the full flow
for all kinds, recording refs whose targets are already reachable, dry runs,
the safety check (including LTS and unknown channel milestones), selection,
push justifications, refusing annotated tags, keeping remote-tracking refs
untouched, an archive ref outside the listed namespaces, re-runs, refs that
move during a run (lease rejection), aborting on rejected deletions, and
concurrent updates of the archive ref.
