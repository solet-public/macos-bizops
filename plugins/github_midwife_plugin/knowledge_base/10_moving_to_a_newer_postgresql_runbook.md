# Moving a Solet to a Newer PostgreSQL Major on a Mac

Tags: knowledge:tag:planning_reference

Article Layer: 2

Article Role: operations_runbook

Article Tags: planning-stage:solet-lifecycle, evidence-category:operations-runbook, domain:local-solet, domain:client-deployment, consumer_profile:both

Embedding Description: Move a Mac solet's existing PostgreSQL 17 data to a newer Homebrew PostgreSQL major, retain the old cluster, and verify the solet after the move.

## Before switching

Homebrew keeps a separate data folder for each major and does not move data when you install or start a newer server. If you only start the newer server, it may be empty: a running solet can still report healthy briefly, but a restart can fail because its database role is missing. Your data remains in the PostgreSQL 17 folder. Before doing a move, to return to that data, replace `N` with the newer major and run these commands (the return was measured on Mac guests):

```bash
brew services stop postgresql@N
brew services start postgresql@17
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<router-label>.plist # if the router is not loaded
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<service-label>.plist # if the service is not loaded
for i in $(seq 1 60); do <name> health >/dev/null 2>&1 && break; sleep 5; done; <name> health
```

Proceed only when health reports `healthy`; otherwise investigate before continuing.

This guide uses `N` for 18, 19, or a later major. Replace it consistently in every command, and replace `<name>` with the solet's name. The move was exercised on Mac guests from 17.12 to 18.7 and 19.0; later majors, two solets on one Mac, a changed `postgresql.conf`, and an old cluster with data checksums have not been exercised. The commands assume the Homebrew data folders and an old cluster without data checksums, as in those guests. Preserve a separate backup before proceeding. If your installation differs or any step fails, stop and investigate before changing either data folder.

## Move the data

1. Stop every solet on this Mac. For each solet name, list its launchd labels; the third column is the label. Boot out each label printed (substitute the actual label):

   ```bash
   launchctl list | grep -E 'local\.solet\.<name>(\.router)?$'
   launchctl bootout gui/$(id -u)/<label>
   ```

   Run the list command again until it prints nothing before proceeding. In the guests this took a few seconds; loading too early failed with `Bootstrap failed: 5: Input/output error`.

2. Install the new major and pgvector, then stop the old server. pgvector's module is needed on the new server before the data arrives: without it `pg_upgrade` refuses missing loadable libraries.

   ```bash
   brew install postgresql@N pgvector
   brew services stop postgresql@17
   ```

3. Before touching the new folder, start the new server, list its databases, and stop it. Confirm that the listing belongs to the new server and contains no database of yours. Only the default databases `postgres`, `template0`, and `template1` are expected in an empty cluster.

   ```bash
   brew services start postgresql@N
   $(brew --prefix)/opt/postgresql@N/bin/psql -d postgres -c "SHOW server_version"
   $(brew --prefix)/opt/postgresql@N/bin/psql -d postgres -l
   brew services stop postgresql@N
   ```

   For an empty new cluster, move its folder aside without deleting it. Choose a destination that does not already exist; the guests used a `.fresh` suffix. Recreate the new cluster without checksums to match the old cluster in the measured move. If the new server cannot start, the listing shows a database of yours, or it cannot establish which server answered, stop and preserve the folder.

   ```bash
   mv $(brew --prefix)/var/postgresql@N $(brew --prefix)/var/postgresql@N.fresh
   $(brew --prefix)/opt/postgresql@N/bin/initdb --locale=en_US.UTF-8 -E UTF-8 --no-data-checksums -D $(brew --prefix)/var/postgresql@N
   ```

4. Make a working directory and run the compatibility check. Continue only when it says `Clusters are compatible`. Then run the same command without `--check`; without `--link` it copies the data and leaves the 17 folder in place. Do not run `./delete_old_cluster.sh`: it deletes the old cluster's data files.

   ```bash
   mkdir -p ~/pg-move && cd ~/pg-move
   $(brew --prefix)/opt/postgresql@N/bin/pg_upgrade -b $(brew --prefix)/opt/postgresql@17/bin -B $(brew --prefix)/opt/postgresql@N/bin -d $(brew --prefix)/var/postgresql@17 -D $(brew --prefix)/var/postgresql@N --check
   $(brew --prefix)/opt/postgresql@N/bin/pg_upgrade -b $(brew --prefix)/opt/postgresql@17/bin -B $(brew --prefix)/opt/postgresql@N/bin -d $(brew --prefix)/var/postgresql@17 -D $(brew --prefix)/var/postgresql@N
   ```

5. Copy the old authentication policy before starting the new server: `pg_upgrade` did not carry the solet's password lines into the new `pg_hba.conf`. Review any settings you changed in `postgresql.conf`, such as the port, and apply them to the new configuration too; that file is not carried over.

   ```bash
   cp $(brew --prefix)/var/postgresql@17/pg_hba.conf $(brew --prefix)/var/postgresql@N/pg_hba.conf
   brew services start postgresql@N
   ```

6. From the same working directory, run the two `vacuumdb` commands printed by `pg_upgrade`. If it wrote `update_extensions.sql`, run it after the server starts; check its output for errors.

   ```bash
   $(brew --prefix)/opt/postgresql@N/bin/vacuumdb --all --analyze-in-stages --missing-stats-only
   $(brew --prefix)/opt/postgresql@N/bin/vacuumdb --all --analyze-only
   $(brew --prefix)/opt/postgresql@N/bin/psql -d postgres -f update_extensions.sql
   ```

7. Load the router launch agent first if you stopped it, then the service launch agent, using their labels from step 1. Wait for health before updating, then check a familiar knowledge search and the doctor. Replace the example query with one whose results you recognize.

   ```bash
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<router-label>.plist # if stopped
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/<service-label>.plist
   for i in $(seq 1 60); do <name> health >/dev/null 2>&1 && break; sleep 5; done; <name> health
   <name> call service_interface::knowledge_service::search '{"query":"<familiar query>","top_k":3}'
   solet doctor <name>
   ```

   Health should show `healthy`; if it does not, stop and investigate. Check that the search answers and what was remembered is there.

Keep the 17 data folder as the old copy. After a successful move, do not start 17 for this solet: its data will no longer contain subsequent changes on the newer server. Dump and restore is not the method described here; if you use it, install pgvector first and read the errors because `psql` can exit 0 despite restore errors.
