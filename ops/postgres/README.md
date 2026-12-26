# PostgreSQL on the Mac with RagLex in Compose

The database runs in its own service. Both modes use the same RagLex image.
Leave `RAGLEX_DB_MODE` unset or set it to `bundled` for the existing database.
The Compose fragments also support the iMac's separate backup service.
Direct CLI runs outside Compose still use `RAGLEX_DB_URL`.

## Choose a native installation

- For a pilot, [Postgres.app 16](https://postgresapp.com/downloads.html)
  is the simplest GUI option. Check the supplied [extensions](https://postgresapp.com/extensions/)
  and enable launch at login. The server depends on the user session.
- For a persistent service, use a versioned PostgreSQL 16 installation and a
  system [LaunchDaemon](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html).
  [Homebrew PostgreSQL 16](https://formulae.brew.sh/formula/postgresql%4016) is
  one option. Check the binaries with their absolute paths. Ensure the server
  has pgvector compiled for **that major version**. Check `pg_available_extensions`
  for `vector`, `pg_trgm`, `pgstattuple` and any other extensions in the source
  dump. The [pgvector build instructions](https://github.com/pgvector/pgvector#installation)
  describe selecting a specific `PG_CONFIG`. A generic Homebrew pgvector install
  may only support newer PostgreSQL versions.

Use one supervisor per cluster. Ordinary `brew services start` runs after login.
A system LaunchDaemon can run outside the user session. Neither can unlock a
FileVault-protected Mac after a cold boot. Plan for unlock, OrbStack startup
and the application and backup drives mounting. Test a real restart before
depending on unattended recovery.

## Native service example

[local.raglex.postgres16.plist](local.raglex.postgres16.plist) is a template
for an Intel Mac. It has no effect until installed. Adapt the binary path and
both directory arguments. Use a new, **separate** native cluster. Never point a
Mac server at the Linux data directory. Check disk ownership with
`diskutil info /Volumes/RagLexPG`. Where ownership is disabled, consider a
[separate APFS volume](https://support.apple.com/guide/disk-utility/add-delete-or-erase-apfs-volumes-dskua9e6a110/mac)
on the same SSD with ownership enabled. Check that the dedicated account can
actually access removable storage and has exclusive permissions on its cluster.
Verify disk capacity for the restore, index rebuild, WAL and temporary files.

1. Provision the cluster once as the service account, using version-specific
   tools, UTF-8 and appropriate locale settings. Configure password authentication
   for loopback TCP, a dedicated login with the rights required for the catalogue
   and its backup, and PostgreSQL log rotation. The template uses `_postgres`,
   loopback port 5433 and a private socket in the cluster directory. Use the
   same database name `raglex` on both servers.
2. After checking the paths and permissions, install the adapted template
   using these commands from this directory. The system job stays in the
   foreground under launchd. A missing data directory causes retries without
   creating a cluster on the boot disk.

   ```sh
   plutil -lint local.raglex.postgres16.plist
   sudo install -o root -g wheel -m 0644 local.raglex.postgres16.plist /Library/LaunchDaemons/
   sudo launchctl bootstrap system /Library/LaunchDaemons/local.raglex.postgres16.plist
   sudo launchctl print system/local.raglex.postgres16
   ```

3. Test connectivity from inside OrbStack through
   [host.docker.internal](https://docs.orbstack.dev/docker/network). Validate
   crash recovery on an isolated test database. To stop a supervised instance
   for maintenance use `sudo launchctl bootout system/local.raglex.postgres16`.
   Stopping only the database process will cause launchd to restart it.

## Restore, verify and switch

The switch changes the connection. It does **no** data migration or replication.

1. Rehearse a logical restore into a separate cluster. Keep the old data and
   a verified backup on another device. Rebuild any omitted derived search
   data through the document search job. Compare counts, recent writes,
   annotations, full-text readiness and representative MCP results. Keep
   production writes on one server throughout. Quiesce the API, scheduler and
   any other writers for final synchronisation. Only start clients after a
   fully verified restore. The startup check cannot detect a partial restore.
2. In the private Compose `.env` (mode 0600), set the external connection
   and switch the mode. The host, port and user shown are the defaults.
   Use a real password in place of the example. Preserve the bundled
   `POSTGRES_PASSWORD` for rollback.

   ```dotenv
   RAGLEX_DB_MODE=external
   RAGLEX_EXTERNAL_DB_HOST=host.docker.internal
   RAGLEX_EXTERNAL_DB_PORT=5433
   RAGLEX_EXTERNAL_DB_USER=raglex
   RAGLEX_EXTERNAL_DB_PASSWORD='replace-me'
   ```

3. Run `docker compose config --quiet` and a **full** `docker compose up -d`.
   On the iMac specify `-f docker-compose.imac.yml` after `docker compose`
   throughout. A restart or a targeted update with `--no-deps` cannot apply
   the whole switch. Check `docker compose ps -a`. The db service still
   exists in the model at scale zero. There should be no db container.
   Avoid printing the rendered configuration with credentials.
4. Check the API, scheduler and backup logs. Confirm a known lookup, a
   complete search and the first backup with a test restore. The clients use
   [libpq environment settings](https://www.postgresql.org/docs/16/libpq-envars.html)
   and `postgresql:///raglex`. On each start, they wait for a writable server,
   pgvector and a nonempty documents table. The iMac backup waits for documents
   before launching its existing dump loop. Check the hostname, secret, port,
   extensions and privileges if the services keep waiting.
5. Before any writes to the new server, rollback is `RAGLEX_DB_MODE=bundled`
   followed by another full `up -d`. After writes, stop clients and reconcile
   the newer data first. Never delete the old volume during a switch.
