# Backup/restore image: the PostgreSQL 17 client tools (the server's digest in
# compose.yml, so pg_dump/pg_restore match), `age` for encryption, and curl for the
# Cloud Storage upload. No gcloud SDK: the upload is one authenticated POST to
# the JSON API with the VM service account's token from the metadata server.
# Nothing secret is baked in; the age *recipient* (public key) comes from the
# environment and the identity (private key) is only ever mounted for a restore.
FROM postgres:17@sha256:97fb53376be3e4fb1a8a61421daa69dcc3bf2fa39bda3259f5245f9a455af1a9

RUN apt-get update \
 && apt-get install -y --no-install-recommends age curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

COPY backup.sh restore.sh /usr/local/bin/
RUN chmod 0755 /usr/local/bin/backup.sh /usr/local/bin/restore.sh

ENTRYPOINT ["/usr/local/bin/backup.sh"]
CMD ["once"]
