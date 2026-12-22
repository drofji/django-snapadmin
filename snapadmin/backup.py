"""
snapadmin/backup.py

3-2-1 database backups for SnapAdmin.

The 3-2-1 rule — **3** copies of your data, on **2** different machines/media,
**1** of them offsite — maps onto four configurable destinations:

  1. ``local``   — a directory on the same server (``SNAPADMIN_BACKUP_LOCAL_DIR``).
                   Always active while backups are enabled; also stages the dump.
  2. ``network`` — a directory on another server on the same network, reachable
                   as a mounted share (NFS/SMB): ``SNAPADMIN_BACKUP_NETWORK_DIR``.
  3. ``remote``  — an offsite server via FTP/FTPS (``SNAPADMIN_BACKUP_FTP_*``).
  4. ``sftp``    — an offsite server over SSH/SFTP (``SNAPADMIN_BACKUP_SFTP_*``),
                   password or private-key auth. Requires the optional ``paramiko``
                   dependency (``pip install django-snapadmin[backup]``). Use this
                   instead of — or alongside — plain FTP for an encrypted offsite copy.
                   Hetzner Storage Box is an SFTP/SCP/WebDAV service, **not S3** —
                   this is the destination for it (host ``uXXXXXX.your-storagebox.de``,
                   port 23).
  5. ``s3``      — any S3-compatible object store (``SNAPADMIN_BACKUP_S3_*``):
                   AWS S3, MinIO, Backblaze B2, Hetzner **Object Storage** (a
                   different product from Storage Box) or Wasabi, selected via
                   ``SNAPADMIN_BACKUP_S3_ENDPOINT_URL``. Requires the optional
                   ``boto3`` dependency (``pip install django-snapadmin[s3]``).

Each destination has its own frequency (``SNAPADMIN_BACKUP_LOCAL_EVERY_HOURS`` /
``_NETWORK_EVERY_HOURS`` / ``_REMOTE_EVERY_HOURS`` / ``_SFTP_EVERY_HOURS`` /
``_S3_EVERY_HOURS``):
``run_due_backups()`` — called
by the ``snapadmin.run_db_backups`` Celery Beat task or from cron via
``manage.py snapadmin_db_backup`` — creates one dump and ships it only to the destinations
whose interval has elapsed. Last-run times persist in a small JSON state file
inside the local backup directory, and every destination keeps at most
``SNAPADMIN_BACKUP_KEEP`` dumps (oldest pruned first).

Dumps are gzip-compressed: a file copy for SQLite, ``pg_dump`` for PostgreSQL.

**Encryption at rest** — set ``SNAPADMIN_BACKUP_AGE_RECIPIENTS`` (a list of one or more
AGE/SSH public keys) and every dump is streamed straight through :mod:`snapadmin.crypto`
before a single byte reaches disk: ``pg_dump``/SQLite → gzip → age → the ``.age``-suffixed
file. No plaintext or plain-gzip artefact is ever written, even transiently. With the
setting empty (the default) nothing changes — this is the exact behaviour described above.

**Sharded backups (#SHARD1h)** — with ``SNAPADMIN_SHARDING['ENABLED']`` on
(:mod:`snapadmin.sharding`), the ``"db"`` bundle part becomes one
``"db.<shard_name>"`` part per shard's *primary* database — never a replica,
the same aliases :func:`snapadmin.sharding.registration.iter_primary_aliases`
gives ``manage.py snap_migrate``. Each shard's dump is produced, checksummed
in the manifest and retention-pruned independently, exactly like the existing
``media``/``env`` parts already are. An un-sharded project's bundle keeps
today's plain ``"db"`` part, byte-for-byte.

**Task-status outcome convention** — :func:`run_due_backups` / :func:`run_backup` report
``status`` (``"ok"`` / ``"partial"`` / ``"noop"`` / ``"disabled"``) and ``failed`` alongside
the existing keys, and **raise** :class:`BackupError` when every destination failed or the
dump itself could not be built — see :mod:`snapadmin.tasks`'s module docstring for the full
convention shared by every scheduled task.
"""

from __future__ import annotations

import ftplib
import functools
import gzip
import hashlib
import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from collections.abc import Iterable
from typing import IO, Any, BinaryIO, Callable, cast

import django
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.utils import timezone

from snapadmin import __version__, crypto
from snapadmin.conf import get_setting
from snapadmin.logging_config import get_logger
from snapadmin.sharding.registration import get_shards, is_sharding_enabled

logger = get_logger(__name__)

DESTINATIONS = ("local", "network", "remote", "sftp", "s3")
BACKUP_PREFIX = "snapadmin-db-"
STATE_FILENAME = ".snapadmin-backup-state.json"

#: Every bundle part's own filename prefix (#BKP1a-4's "loose files" design).
#: "keep N" retention runs once per prefix, independently, so a run that
#: includes media doesn't starve the db dump's retention headroom.
PART_PREFIXES = {
    "db": BACKUP_PREFIX,
    "media": "snapadmin-media-",
    "env": "snapadmin-env-",
    "manifest": "snapadmin-manifest-",
}

#: Parts SNAPADMIN_BACKUP_INCLUDE may name.
BACKUP_PARTS = ("db", "media", "env")


class BackupError(Exception):
    """Raised when a database dump cannot be produced."""


@dataclass(frozen=True)
class BackupConfig:
    """Snapshot of all SNAPADMIN_BACKUP_* settings with their defaults."""

    enabled: bool
    keep: int
    local_dir: Path
    local_every_hours: int
    network_dir: str
    network_every_hours: int
    ftp_host: str
    ftp_port: int
    ftp_user: str
    ftp_password: str
    ftp_dir: str
    ftp_tls: bool
    remote_every_hours: int
    sftp_host: str
    sftp_port: int
    sftp_user: str
    sftp_password: str
    sftp_key_file: str
    sftp_known_hosts: str
    sftp_dir: str
    sftp_every_hours: int
    s3_bucket: str
    s3_prefix: str
    s3_endpoint_url: str
    s3_region: str
    s3_access_key_id: str
    s3_secret_access_key: str
    s3_every_hours: int
    age_recipients: list[str]
    age_identity_file: str
    age_backend: str
    age_binary_path: str
    include: list[str]
    media_exclude: list[str]
    env_file: str
    media_size_warning_bytes: int
    align_to_schedule: bool
    # Grandfather-father-son tiers beside ``keep`` (#EXT3u); 0 = off.
    keep_daily: int = 0
    keep_weekly: int = 0
    keep_monthly: int = 0

    @property
    def retention(self) -> "_RetentionPolicy":
        """The policy every destination prunes with (:func:`_select_stale`)."""
        return _RetentionPolicy(self.keep, self.keep_daily, self.keep_weekly, self.keep_monthly)


def get_backup_config() -> BackupConfig:
    """Read the SNAPADMIN_BACKUP_* settings, applying documented defaults."""
    return BackupConfig(
        enabled=bool(get_setting("SNAPADMIN_BACKUP_ENABLED", False)),
        keep=int(get_setting("SNAPADMIN_BACKUP_KEEP", 7)),
        local_dir=Path(get_setting("SNAPADMIN_BACKUP_LOCAL_DIR", "backups")),
        local_every_hours=int(get_setting("SNAPADMIN_BACKUP_LOCAL_EVERY_HOURS", 24)),
        network_dir=str(get_setting("SNAPADMIN_BACKUP_NETWORK_DIR", "")),
        network_every_hours=int(get_setting("SNAPADMIN_BACKUP_NETWORK_EVERY_HOURS", 24)),
        ftp_host=str(get_setting("SNAPADMIN_BACKUP_FTP_HOST", "")),
        ftp_port=int(get_setting("SNAPADMIN_BACKUP_FTP_PORT", 21)),
        ftp_user=str(get_setting("SNAPADMIN_BACKUP_FTP_USER", "")),
        ftp_password=str(get_setting("SNAPADMIN_BACKUP_FTP_PASSWORD", "")),
        ftp_dir=str(get_setting("SNAPADMIN_BACKUP_FTP_DIR", "/")),
        ftp_tls=bool(get_setting("SNAPADMIN_BACKUP_FTP_TLS", False)),
        remote_every_hours=int(get_setting("SNAPADMIN_BACKUP_REMOTE_EVERY_HOURS", 168)),
        sftp_host=str(get_setting("SNAPADMIN_BACKUP_SFTP_HOST", "")),
        sftp_port=int(get_setting("SNAPADMIN_BACKUP_SFTP_PORT", 22)),
        sftp_user=str(get_setting("SNAPADMIN_BACKUP_SFTP_USER", "")),
        sftp_password=str(get_setting("SNAPADMIN_BACKUP_SFTP_PASSWORD", "")),
        sftp_key_file=str(get_setting("SNAPADMIN_BACKUP_SFTP_KEY_FILE", "")),
        sftp_known_hosts=str(get_setting("SNAPADMIN_BACKUP_SFTP_KNOWN_HOSTS", "")),
        sftp_dir=str(get_setting("SNAPADMIN_BACKUP_SFTP_DIR", "/")),
        sftp_every_hours=int(get_setting("SNAPADMIN_BACKUP_SFTP_EVERY_HOURS", 168)),
        s3_bucket=str(get_setting("SNAPADMIN_BACKUP_S3_BUCKET", "")),
        s3_prefix=str(get_setting("SNAPADMIN_BACKUP_S3_PREFIX", "")),
        s3_endpoint_url=str(get_setting("SNAPADMIN_BACKUP_S3_ENDPOINT_URL", "")),
        s3_region=str(get_setting("SNAPADMIN_BACKUP_S3_REGION", "")),
        s3_access_key_id=str(get_setting("SNAPADMIN_BACKUP_S3_ACCESS_KEY_ID", "")),
        s3_secret_access_key=str(get_setting("SNAPADMIN_BACKUP_S3_SECRET_ACCESS_KEY", "")),
        s3_every_hours=int(get_setting("SNAPADMIN_BACKUP_S3_EVERY_HOURS", 168)),
        age_recipients=list(get_setting("SNAPADMIN_BACKUP_AGE_RECIPIENTS", None) or []),
        age_identity_file=str(get_setting("SNAPADMIN_BACKUP_AGE_IDENTITY_FILE", "")),
        age_backend=str(get_setting("SNAPADMIN_BACKUP_AGE_BACKEND", "auto")),
        age_binary_path=str(get_setting("SNAPADMIN_BACKUP_AGE_BINARY_PATH", "")),
        include=list(get_setting("SNAPADMIN_BACKUP_INCLUDE", None) or ["db"]),
        media_exclude=list(get_setting("SNAPADMIN_BACKUP_MEDIA_EXCLUDE", None) or []),
        env_file=str(get_setting("SNAPADMIN_BACKUP_ENV_FILE", "") or ""),
        media_size_warning_bytes=int(
            get_setting("SNAPADMIN_BACKUP_MEDIA_SIZE_WARNING_BYTES", 10 * 1024**3)
        ),
        align_to_schedule=bool(get_setting("SNAPADMIN_BACKUP_ALIGN_TO_SCHEDULE", False)),
        keep_daily=int(get_setting("SNAPADMIN_BACKUP_KEEP_DAILY", 0)),
        keep_weekly=int(get_setting("SNAPADMIN_BACKUP_KEEP_WEEKLY", 0)),
        keep_monthly=int(get_setting("SNAPADMIN_BACKUP_KEEP_MONTHLY", 0)),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Dump creation
# ─────────────────────────────────────────────────────────────────────────────


def _shard_primary_targets() -> list[tuple[str, str]]:
    """``[(shard_name, primary_alias), ...]``, sorted by shard name.

    Empty when ``SNAPADMIN_SHARDING`` is off or misconfigured — degrades the
    same way :func:`snapadmin.sharding.registration.configure_sharding` and
    :func:`~snapadmin.sharding.router.SnapAdminRouter.allow_migrate` do,
    since a broken sharding config must not stop backups on the default
    database from running. ``manage.py check`` already reports the same
    misconfiguration loudly (``snapadmin.E013``).
    """
    if not is_sharding_enabled():
        return []
    try:
        shards = get_shards()
    except ImproperlyConfigured:
        return []
    return [(name, shard.primary_alias) for name, shard in sorted(shards.items())]


def _sqlite_source_path(db: dict) -> str:
    source = str(db["NAME"])
    if source == ":memory:" or "mode=memory" in source:
        raise BackupError("Cannot back up an in-memory SQLite database.")
    return source


def _as_binary(stream: object) -> IO[bytes]:
    """A gzip/pipe stream as the binary file object these helpers read and write.

    ``gzip.open(..., "wb")`` and ``gzip.GzipFile`` provide the whole binary-file
    surface used here (``read``/``write``/``close``), but typeshed does not
    declare ``GzipFile`` as an ``IO[bytes]``, so the call sites say so once here
    instead of each carrying its own suppression.
    """
    return cast(IO[bytes], stream)


def _copy_sqlite_into(db: dict, writer: IO[bytes]) -> None:
    with open(_sqlite_source_path(db), "rb") as src:
        shutil.copyfileobj(src, writer)


def _postgres_dump_command(db: dict) -> tuple[list[str], dict]:
    command = [
        "pg_dump",
        "--no-password",
        "-h",
        str(db.get("HOST") or "localhost"),
        "-p",
        str(db.get("PORT") or "5432"),
        "-U",
        str(db.get("USER") or ""),
        str(db.get("NAME") or ""),
    ]
    env = {**os.environ, "PGPASSWORD": str(db.get("PASSWORD") or "")}
    return command, env


def _copy_postgres_into(db: dict, writer: IO[bytes]) -> None:
    command, env = _postgres_dump_command(db)
    # Stream pg_dump's stdout straight into the writer so the whole uncompressed
    # dump never has to fit in memory at once — a large database would OOM the
    # worker otherwise.
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)  # noqa: S603 - argv list, no shell
    # Both pipes were requested above, so neither stream is None.
    shutil.copyfileobj(cast(IO[bytes], process.stdout), writer)
    stderr_output = cast(IO[bytes], process.stderr).read()
    returncode = process.wait()
    if returncode != 0:
        raise BackupError(f"pg_dump failed: {stderr_output.decode(errors='replace')}")


def _mysql_dump_command(db: dict) -> tuple[list[str], dict]:
    command = [
        "mysqldump",
        "-h",
        str(db.get("HOST") or "localhost"),
        "-P",
        str(db.get("PORT") or "3306"),
        "-u",
        str(db.get("USER") or ""),
        str(db.get("NAME") or ""),
    ]
    # MYSQL_PWD, never a command-line argument — mirrors PGPASSWORD above so
    # the password never appears in `ps`/process-list output.
    env = {**os.environ, "MYSQL_PWD": str(db.get("PASSWORD") or "")}
    return command, env


def _copy_mysql_into(db: dict, writer: IO[bytes]) -> None:
    command, env = _mysql_dump_command(db)
    # Stream mysqldump's stdout straight into the writer, same reasoning as
    # the Postgres branch above — a large database must never have to fit in
    # memory at once.
    try:
        process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)  # noqa: S603 - argv list, no shell
    except FileNotFoundError as exc:
        raise BackupError("mysqldump is not installed or not on PATH.") from exc
    # Both pipes were requested above, so neither stream is None.
    shutil.copyfileobj(cast(IO[bytes], process.stdout), writer)
    stderr_output = cast(IO[bytes], process.stderr).read()
    returncode = process.wait()
    if returncode != 0:
        raise BackupError(f"mysqldump failed: {stderr_output.decode(errors='replace')}")


#: A user's run label (``--label``) sits between ``+`` signs, a character the
#: label itself and SnapAdmin's part prefixes never contain: retention drops the
#: segment again, so a label never opens a part of its own, and one that reads
#: like a shard name stays apart from that shard's files.
_RUN_LABEL_SEGMENT_RE = re.compile(r"\+[A-Za-z0-9_][A-Za-z0-9._-]{0,39}\+")
_RUN_LABEL_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,39}")


def _run_label_segment(run_label: str | None) -> str:
    """The filename segment for ``run_label``; ``""`` without one."""
    if run_label is None:
        return ""
    # A run timestamp inside the label would be read as the file's own.
    if not _RUN_LABEL_RE.fullmatch(run_label) or re.search(r"\d{8}-\d{6}", run_label):
        raise BackupError(
            f"Invalid backup label {run_label!r}: use 1-40 characters from A-Z a-z 0-9 . _ -, "
            "not starting with '.' or '-' and without a YYYYMMDD-HHMMSS timestamp."
        )
    return f"+{run_label}+"


def _unlabelled(name: str) -> str:
    return _RUN_LABEL_SEGMENT_RE.sub("", name)


def _time_order(name: str) -> tuple[str, str]:
    """Sort key: chronological within one part, whatever the run labels say."""
    return _unlabelled(name), name


def create_db_dump(
    target_dir: Path,
    *,
    alias: str = "default",
    label: str | None = None,
    run_label: str | None = None,
) -> Path:
    """Produce a gzip-compressed dump of the ``alias`` database in target_dir.

    ``label`` (unset by default — the plain, unsharded filename, unchanged)
    embeds a shard identifier into the filename when backing up one shard's
    primary among several, so two shards backed up in the same run never
    collide on the same timestamped name — see
    :func:`build_backup_bundle`'s sharded branch and :func:`_shard_primary_targets`.

    ``run_label`` is the operator's own tag (``--label``), written as
    ``+<run_label>+`` before the timestamp; retention ignores it.
    """
    db = settings.DATABASES[alias]
    engine = db["ENGINE"]
    stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    target_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"{BACKUP_PREFIX}{label}-" if label else BACKUP_PREFIX
    prefix += _run_label_segment(run_label)

    if "sqlite" in engine:
        out = target_dir / f"{prefix}{stamp}.sqlite3.gz"
        with gzip.open(out, "wb") as dst:
            _copy_sqlite_into(db, _as_binary(dst))
        return out

    if "postgresql" in engine:
        out = target_dir / f"{prefix}{stamp}.sql.gz"
        try:
            with gzip.open(out, "wb") as dst:
                _copy_postgres_into(db, _as_binary(dst))
        except BackupError:
            out.unlink(missing_ok=True)
            raise
        return out

    if "mysql" in engine:
        out = target_dir / f"{prefix}{stamp}.sql.gz"
        try:
            with gzip.open(out, "wb") as dst:
                _copy_mysql_into(db, _as_binary(dst))
        except BackupError:
            out.unlink(missing_ok=True)
            raise
        return out

    raise BackupError(f"Unsupported database engine for backups: {engine}")


# ─────────────────────────────────────────────────────────────────────────────
# Encrypted dump creation — #BKP1b
#
# The encrypted path never materializes a plaintext or plain-gzip artefact on
# disk, not even transiently: the dump is gzip-compressed and AGE-encrypted in
# one continuous stream, using a real OS pipe (`os.pipe()`) so memory stays
# bounded exactly like the pg_dump-into-gzip streaming above. A background
# thread produces gzip-compressed bytes into the pipe's write end; the read
# end is handed straight to `crypto.encrypt_stream` as its source. The output
# is written to a `.tmp` file and only `os.replace()`d into its final name once
# the whole pipeline has completed without error — any failure anywhere (the
# dump itself, gzip, or encryption) leaves no file at all behind, not a
# corrupt or partial one.
# ─────────────────────────────────────────────────────────────────────────────


class _ProducerThread(threading.Thread):
    """Runs `producer(write_end)` in the background, capturing any exception
    so the reader side can re-raise it via `check()` once done reading."""

    def __init__(self, producer: Callable[[IO[bytes]], None], write_fh: IO[bytes]) -> None:
        super().__init__(daemon=True)
        self._producer = producer
        self._write_fh = write_fh
        self.exception: BaseException | None = None

    def run(self) -> None:
        try:
            self._producer(self._write_fh)
        except BaseException as exc:  # noqa: BLE001 - re-raised on the reader side via check()
            self.exception = exc
        finally:
            try:
                self._write_fh.close()
            except BrokenPipeError:
                # The reader side may already be gone — e.g. encrypt_stream
                # failed (bad recipient, missing backend) before it ever read
                # anything, and create_encrypted_db_dump's cleanup closed the
                # read end while we were still writing. Nothing was listening
                # any more, so there is nothing left to flush; the producer's
                # own exception (if any) is still captured above regardless.
                pass

    def check(self) -> None:
        """Join the thread and re-raise its exception, if any."""
        self.join()
        if self.exception is not None:
            raise self.exception


def _stream_through_pipe(
    producer: Callable[[IO[bytes]], None],
) -> tuple[IO[bytes], _ProducerThread]:
    """Return (reader, thread): bytes `producer` writes become readable from `reader`.

    A real OS pipe applies natural backpressure (its own small buffer), so
    nothing is buffered in full — the same streaming guarantee the
    pg_dump-into-gzip path above already has.
    """
    read_fd, write_fd = os.pipe()
    reader = os.fdopen(read_fd, "rb")
    writer = os.fdopen(write_fd, "wb")
    thread = _ProducerThread(producer, writer)
    thread.start()
    return reader, thread


def _gzip_into(writer: IO[bytes], copy_fn: Callable[[IO[bytes]], None]) -> None:
    with gzip.GzipFile(fileobj=writer, mode="wb") as gz:
        copy_fn(_as_binary(gz))


def create_encrypted_db_dump(
    target_dir: Path,
    config: BackupConfig,
    *,
    alias: str = "default",
    label: str | None = None,
    run_label: str | None = None,
) -> Path:
    """Like :func:`create_db_dump`, but gzip-then-AGE-encrypted in one stream.

    Requires ``config.age_recipients`` to be non-empty (checked by the caller,
    which is what decides whether to call this function or the plain one at
    all — see :func:`run_backup`). ``alias``/``label``/``run_label`` mean exactly
    what they mean on :func:`create_db_dump`.
    """
    db = settings.DATABASES[alias]
    engine = db["ENGINE"]
    stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    target_dir.mkdir(parents=True, exist_ok=True)
    prefix = f"{BACKUP_PREFIX}{label}-" if label else BACKUP_PREFIX
    prefix += _run_label_segment(run_label)

    if "sqlite" in engine:
        _sqlite_source_path(db)  # validate early, before the pipe thread starts
        copy_fn = functools.partial(_copy_sqlite_into, db)
        suffix = "sqlite3.gz.age"
    elif "postgresql" in engine:
        copy_fn = functools.partial(_copy_postgres_into, db)
        suffix = "sql.gz.age"
    elif "mysql" in engine:
        copy_fn = functools.partial(_copy_mysql_into, db)
        suffix = "sql.gz.age"
    else:
        raise BackupError(f"Unsupported database engine for backups: {engine}")

    out = target_dir / f"{prefix}{stamp}.{suffix}"
    tmp = out.with_name(out.name + ".tmp")
    reader, thread = _stream_through_pipe(lambda w: _gzip_into(w, copy_fn))
    try:
        with open(tmp, "wb") as dst:
            crypto.encrypt_stream(
                cast(BinaryIO, reader),
                dst,
                config.age_recipients,
                backend=config.age_backend,
                binary_path=config.age_binary_path,
            )
        thread.check()
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        reader.close()
        thread.join(timeout=5)
    tmp.replace(out)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# Bundle parts — media and env — #BKP1c
#
# Same atomic-write discipline as the encrypted db dump above: written to a
# `.tmp` file in target_dir, `os.replace()`d into place only once the whole
# part has been produced without error. When recipients are configured both
# parts are streamed through the same OS-pipe + `crypto.encrypt_stream`
# plumbing `create_encrypted_db_dump` already established; unencrypted, they
# are written directly.
# ─────────────────────────────────────────────────────────────────────────────


def _iter_media_files(media_root: Path, exclude: list[str]) -> list[Path]:
    """Every regular file under media_root, skipping any glob-matched path.

    A glob is matched against the path relative to media_root (e.g.
    "cache/**" or "*.tmp"), mirroring how `.gitignore`-style excludes read.
    Called only once :func:`create_media_bundle` has confirmed media_root is
    an existing directory.
    """
    files = sorted(p for p in media_root.rglob("*") if p.is_file())
    if not exclude:
        return files
    return [
        p for p in files if not any(p.relative_to(media_root).match(pattern) for pattern in exclude)
    ]


def _tar_media_into(
    media_root: Path, files: list[Path], writer: IO[bytes], warning_bytes: int
) -> None:
    """Write every file in `files` into a tar stream on `writer`.

    An unreadable file (permission error, vanished between listing and read,
    a broken symlink) is skipped with a warning — a broken thumbnail must not
    cost you the database. Total size is tracked purely to log a warning past
    `warning_bytes`; nothing is buffered to compute it, each file's own size
    (from `stat()`) is added as it streams.
    """
    import tarfile

    total_bytes = 0
    warned = False
    with tarfile.open(fileobj=writer, mode="w|") as tar:
        for path in files:
            try:
                arcname = str(path.relative_to(media_root))
                tar.add(path, arcname=arcname, recursive=False)
                total_bytes += path.stat().st_size
            except OSError as exc:
                logger.warning("media_backup_file_skipped", path=str(path), error=str(exc))
                continue
            if not warned and total_bytes > warning_bytes:
                warned = True
                logger.warning(
                    "media_backup_size_warning",
                    total_bytes=total_bytes,
                    threshold_bytes=warning_bytes,
                )


def create_media_bundle(target_dir: Path, config: BackupConfig, stamp: str) -> Path | None:
    """Tar (and optionally encrypt) MEDIA_ROOT into target_dir. None if MEDIA_ROOT is unset/missing.

    Streamed throughout — the tar is built directly into the pipe/file, never
    assembled in memory or as an intermediate plaintext file on disk before
    encryption, exactly like :func:`create_encrypted_db_dump`.
    """
    media_root_setting = str(getattr(settings, "MEDIA_ROOT", "") or "")
    if not media_root_setting or not Path(media_root_setting).is_dir():
        logger.warning("media_backup_skipped", reason="MEDIA_ROOT not set or missing")
        return None
    media_root = Path(media_root_setting)

    files = _iter_media_files(media_root, config.media_exclude)
    tar_fn = functools.partial(
        _tar_media_into, media_root, files, warning_bytes=config.media_size_warning_bytes
    )

    if config.age_recipients:
        out = target_dir / f"{PART_PREFIXES['media']}{stamp}.tar.gz.age"
        tmp = out.with_name(out.name + ".tmp")
        reader, thread = _stream_through_pipe(lambda w: _gzip_into(w, tar_fn))
        try:
            with open(tmp, "wb") as dst:
                crypto.encrypt_stream(
                    cast(BinaryIO, reader),
                    dst,
                    config.age_recipients,
                    backend=config.age_backend,
                    binary_path=config.age_binary_path,
                )
            thread.check()
        except Exception:
            tmp.unlink(missing_ok=True)
            raise
        finally:
            reader.close()
            thread.join(timeout=5)
        tmp.replace(out)
        return out

    out = target_dir / f"{PART_PREFIXES['media']}{stamp}.tar.gz"
    tmp = out.with_name(out.name + ".tmp")
    try:
        with gzip.open(tmp, "wb") as dst:
            tar_fn(_as_binary(dst))
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(out)
    return out


def check_env_requires_encryption(config: BackupConfig) -> None:
    """Runtime twin of ``snapadmin.E007`` — fails closed even if reached another way.

    The startup system check catches the common case; this guard exists for
    the case the check's own docstring calls out: recipients configured, then
    cleared, without a restart. Never let a plaintext ``.env`` reach a backup
    destination.
    """
    if "env" in config.include and not config.age_recipients:
        raise BackupError(
            "SNAPADMIN_BACKUP_INCLUDE includes 'env' but SNAPADMIN_BACKUP_AGE_RECIPIENTS "
            "is empty — refusing to write an unencrypted .env file to a backup destination."
        )


def create_env_bundle(target_dir: Path, config: BackupConfig, stamp: str) -> Path | None:
    """Encrypt the configured .env file into target_dir. None if it doesn't exist.

    Always encrypted — :func:`check_env_requires_encryption` (called by
    :func:`build_backup_bundle` before this ever runs) guarantees recipients
    are configured whenever this function is reached at all.
    """
    check_env_requires_encryption(config)
    env_path = Path(config.env_file) if config.env_file else None
    if not env_path or not env_path.is_file():
        logger.warning("env_backup_skipped", reason="SNAPADMIN_BACKUP_ENV_FILE not set or missing")
        return None

    out = target_dir / f"{PART_PREFIXES['env']}{stamp}.age"
    tmp = out.with_name(out.name + ".tmp")
    try:
        with open(env_path, "rb") as reader, open(tmp, "wb") as writer:
            crypto.encrypt_stream(
                cast(BinaryIO, reader),
                writer,
                config.age_recipients,
                backend=config.age_backend,
                binary_path=config.age_binary_path,
            )
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(out)
    return out


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(
    target_dir: Path,
    config: BackupConfig,
    stamp: str,
    parts: dict[str, Path],
    *,
    run_label: str | None = None,
) -> Path:
    """Write the always-unencrypted manifest.json sidecar for one backup run.

    Never encrypted — it must be readable without an identity, for
    `snapadmin_restore --list` and for the "this bundle needs --identity"
    message. Contains no secrets: part names, per-part *ciphertext* checksum
    (so a truncated upload is caught before any decrypt attempt), versions,
    timestamp, and the full recipient list (public keys, safe to print).
    """
    manifest_name = f"{PART_PREFIXES['manifest']}{_run_label_segment(run_label)}{stamp}.json"
    manifest = {
        "snapadmin_version": __version__,
        "django_version": django.get_version(),
        "db_engine": settings.DATABASES["default"]["ENGINE"],
        "timestamp": stamp,
        "encrypted": bool(config.age_recipients),
        "recipients": list(config.age_recipients),
        "recipient_fingerprints": [crypto.fingerprint(r) for r in config.age_recipients],
        "parts": {
            name: {"filename": path.name, "sha256": sha256_file(path)}
            for name, path in parts.items()
        },
        # How to get this bundle's data back — printed as-is by `snapadmin_restore
        # --list` so an operator with no docs open still knows the next command.
        "restore_hint": f"python manage.py snapadmin_restore {manifest_name}"
        + (" --identity <path-to-identity-file>" if config.age_recipients else ""),
    }
    out = target_dir / manifest_name
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True))
    return out


def build_backup_bundle(
    target_dir: Path, config: BackupConfig, *, run_label: str | None = None
) -> dict[str, Path]:
    """Produce every part named in config.include, plus the manifest.

    Returns a dict keyed by part name to the produced file. A part whose
    builder returns None (media/env with nothing to back up) is simply
    absent from the result — the manifest still lists only what actually
    exists. With ``SNAPADMIN_SHARDING`` enabled, the ``"db"`` entry becomes
    one ``"db.<shard_name>"`` entry per shard's *primary* (never a replica —
    see :func:`_shard_primary_targets`), each independently produced,
    checksummed and, on retention, pruned — a plain ``"db"`` key is used only
    when sharding is off, so an existing single-database project's bundle
    shape (part name, filename, retention grouping) is byte-for-byte
    unchanged.
    """
    check_env_requires_encryption(config)  # fail closed before any part is built
    stamp = timezone.now().strftime("%Y%m%d-%H%M%S")
    target_dir.mkdir(parents=True, exist_ok=True)
    labelled: dict[str, str] = {} if run_label is None else {"run_label": run_label}

    parts: dict[str, Path] = {}
    for name in config.include:
        if name == "db":
            shard_targets = _shard_primary_targets()
            if shard_targets:
                for shard_name, alias in shard_targets:
                    dump = (
                        create_encrypted_db_dump(
                            target_dir, config, alias=alias, label=shard_name, **labelled
                        )
                        if config.age_recipients
                        else create_db_dump(target_dir, alias=alias, label=shard_name, **labelled)
                    )
                    parts[f"db.{shard_name}"] = dump
            else:
                dump = (
                    create_encrypted_db_dump(target_dir, config, **labelled)
                    if config.age_recipients
                    else create_db_dump(target_dir, **labelled)
                )
                parts["db"] = dump
        elif name == "media":
            media = create_media_bundle(target_dir, config, stamp)
            if media is not None:
                parts["media"] = media
        elif name == "env":
            env = create_env_bundle(target_dir, config, stamp)
            if env is not None:
                parts["env"] = env
        else:
            raise BackupError(
                f"Unknown SNAPADMIN_BACKUP_INCLUDE part: {name!r} (expected one of {BACKUP_PARTS})."
            )

    manifest = write_manifest(target_dir, config, stamp, parts, run_label=run_label)
    parts["manifest"] = manifest
    return parts


# ─────────────────────────────────────────────────────────────────────────────
# Destinations
# ─────────────────────────────────────────────────────────────────────────────

#: Every part filename this module writes follows ``{prefix}{stamp}.{ext}``
#: with ``stamp = strftime("%Y%m%d-%H%M%S")`` — an 8-digit date, a dash, a
#: 6-digit time, immediately followed by a dot. Matching that shape and
#: capturing everything before it recovers the exact prefix a file was
#: written with, whether or not it carries a shard segment (#SHARD1h) —
#: "snapadmin-db-shard_1-20260826-000000.sql.gz" and
#: "snapadmin-db-20260826-000000.sql.gz" both resolve correctly with the one
#: pattern, no shard-specific special-casing needed.
_STAMP_SUFFIX_RE = re.compile(r"^(.+?)\d{8}-\d{6}\.")


def _part_prefix_for(name: str) -> str:
    """The stored filename's own part prefix, e.g. "snapadmin-media-20260826….tar.gz.age" -> "snapadmin-media-".

    Retention prunes per part (#BKP1a-4): a run that includes media must not
    starve the db dump's retention headroom, so "keep N" means "keep N of
    each part", not N total — and, since #SHARD1h, "keep N of each shard's
    db dump" too, for the same reason. Falls back to BACKUP_PREFIX for any
    name that (unexpectedly) carries no recognisable timestamp, preserving
    today's only-`db`-exists behaviour exactly.
    """
    match = _STAMP_SUFFIX_RE.match(_unlabelled(name))
    return match.group(1) if match else BACKUP_PREFIX


@dataclass(frozen=True)
class _RetentionPolicy:
    """What a destination keeps of one part's backups (#EXT3u).

    ``keep_last`` newest runs, plus the newest backup of each of the
    ``keep_daily`` most recent days, ``keep_weekly`` ISO weeks and
    ``keep_monthly`` months **that have a backup** (the borg/restic reading:
    counted over the backups, never over the clock). A tier of 0 is off.
    """

    keep_last: int
    keep_daily: int = 0
    keep_weekly: int = 0
    keep_monthly: int = 0


#: The run timestamp inside a part filename (or an S3 key carrying a prefix).
_RUN_STAMP_RE = re.compile(r"(\d{8}-\d{6})\.")


def _run_time(name: str) -> datetime | None:
    match = _RUN_STAMP_RE.search(name)
    if match is None:
        return None
    try:
        return datetime.strptime(match.group(1), "%Y%m%d-%H%M%S")
    except ValueError:
        return None


def _select_stale(names: Iterable[str], policy: _RetentionPolicy) -> list[str]:
    """The backups ``policy`` lets go, oldest first — the one retention rule every
    destination prunes with (#EXT3u).

    Names sort chronologically (``{prefix}{YYYYMMDD-HHMMSS}.{ext}``), so the
    newest ``keep_last`` are the last ones; with no tier set this is exactly the
    ``names[:-keep]`` slice every destination used to carry its own copy of.
    The newest backup is always kept: ``keep_last`` below 1 used to delete every
    backup, the one just written included. A name with no readable timestamp
    takes part in ``keep_last`` only.
    """
    ordered = sorted(set(names), key=_time_order)
    if not ordered:
        return []
    kept = set(ordered[-max(policy.keep_last, 1) :])
    dated = [(name, stamp) for name in ordered if (stamp := _run_time(name)) is not None]
    tiers = (
        (policy.keep_daily, lambda stamp: stamp.date()),
        (policy.keep_weekly, lambda stamp: stamp.isocalendar()[:2]),
        (policy.keep_monthly, lambda stamp: (stamp.year, stamp.month)),
    )
    for count, period_of in tiers:
        if count <= 0:
            continue
        newest_per_period: dict[Any, str] = {}
        for name, stamp in dated:  # ascending, so the last name per period is its newest
            newest_per_period[period_of(stamp)] = name
        kept.update(list(newest_per_period.values())[-count:])
    return [name for name in ordered if name not in kept]


def _of_part(names: Iterable[str], prefix: str, strip: str = "") -> list[str]:
    """The names that belong to exactly the part ``prefix`` names.

    A string prefix is not enough: shard ``eu``'s ``snapadmin-db-eu-`` is a prefix
    of shard ``eu-west``'s files, and the unsharded ``snapadmin-db-`` of every
    shard's — which sort after it, so retention kept the other part's files and
    deleted this one's, the dump just written included. ``strip`` is a location
    prefix (an S3 key prefix) in front of the file name.
    """
    of_part = []
    for name in names:
        if not name.startswith(strip):
            continue
        # Only a file this module wrote — ``{prefix}{run timestamp}.{ext}`` — and whose
        # own prefix is exactly this part's. A name with no run timestamp (a manual
        # copy, a foreign file of a shared directory) is never this part's backup:
        # retention neither deletes it nor lets it take a kept slot.
        match = _STAMP_SUFFIX_RE.match(_unlabelled(name[len(strip) :]))
        if match is not None and match.group(1) == prefix:
            of_part.append(name)
    return of_part


def _prune_directory(directory: Path, policy: _RetentionPolicy, prefix: str) -> int:
    """Delete the files of the part `prefix` in a directory that `policy` lets go."""
    names = _of_part((path.name for path in directory.glob(f"{prefix}*")), prefix)
    stale = _select_stale(names, policy)
    for name in stale:
        (directory / name).unlink()
    return len(stale)


def store_local(dump: Path, config: BackupConfig) -> str:
    config.local_dir.mkdir(parents=True, exist_ok=True)
    target = config.local_dir / dump.name
    if dump.parent != config.local_dir:
        shutil.copy2(dump, target)
    _prune_directory(config.local_dir, config.retention, _part_prefix_for(dump.name))
    return str(target)


def store_network(dump: Path, config: BackupConfig) -> str:
    if not config.network_dir:
        raise BackupError("SNAPADMIN_BACKUP_NETWORK_DIR is not configured.")
    directory = Path(config.network_dir)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / dump.name
    shutil.copy2(dump, target)
    _prune_directory(directory, config.retention, _part_prefix_for(dump.name))
    return str(target)


def store_remote_ftp(dump: Path, config: BackupConfig) -> str:
    if not config.ftp_host:
        raise BackupError("SNAPADMIN_BACKUP_FTP_HOST is not configured.")
    ftp_class = ftplib.FTP_TLS if config.ftp_tls else ftplib.FTP
    # A hung offsite server must not block the worker forever.
    ftp = ftp_class(timeout=60)
    ftp.connect(config.ftp_host, config.ftp_port)
    ftp.login(config.ftp_user, config.ftp_password)
    if config.ftp_tls:
        # ftp_class above is FTP_TLS exactly when this branch runs; plain FTP
        # has no prot_p (and would have nothing to protect).
        cast(ftplib.FTP_TLS, ftp).prot_p()
    try:
        try:
            ftp.cwd(config.ftp_dir)
        except ftplib.error_perm:
            ftp.mkd(config.ftp_dir)
            ftp.cwd(config.ftp_dir)
        with open(dump, "rb") as fh:
            ftp.storbinary(f"STOR {dump.name}", fh)
        # Retention on the remote end: timestamped names sort chronologically,
        # pruned per part prefix so media/env/manifest don't share db's budget.
        prefix = _part_prefix_for(dump.name)
        for name in _select_stale(_of_part(ftp.nlst(), prefix), config.retention):
            ftp.delete(name)
    finally:
        ftp.quit()
    return f"ftp://{config.ftp_host}:{config.ftp_port}{config.ftp_dir.rstrip('/')}/{dump.name}"


def _load_sftp_host_keys(client: Any, config: BackupConfig) -> None:
    """Populate ``client``'s trusted host keys for the SFTP destination.

    Unset (the default), this is ``load_system_host_keys()`` — byte-for-byte
    the behaviour every earlier release had. paramiko then expands
    ``~/.ssh/known_hosts`` against the **running process's** ``HOME`` and
    swallows the error if it is not there, which is a trap in a container: a
    ``docker exec`` without a ``USER`` line runs as root with ``HOME=/root``,
    so a ``known_hosts`` correctly baked into the image at
    ``/home/<svc>/.ssh/known_hosts`` is simply not seen. The failure that
    follows — ``Server '[host]:23' not found in known_hosts`` — sends the
    operator looking for a missing host key that is in fact right there.

    ``SNAPADMIN_BACKUP_SFTP_KNOWN_HOSTS`` names the file outright and takes the
    ``HOME`` lookup out of the picture. It **replaces** the default rather than
    adding to it, the way OpenSSH's own ``UserKnownHostsFile`` does: pinning a
    path must not silently widen trust to whatever the running user's home
    directory happens to contain. An unreadable file is a hard failure naming
    the setting — unlike the no-argument form, paramiko does raise for a
    filename it was handed, and a bare ``FileNotFoundError`` out of a backup
    run says nothing about which setting produced the path.
    """
    if not config.sftp_known_hosts:
        client.load_system_host_keys()  # honour ~/.ssh/known_hosts if present
        return
    try:
        client.load_host_keys(config.sftp_known_hosts)
    except OSError as exc:
        raise BackupError(
            f"SNAPADMIN_BACKUP_SFTP_KNOWN_HOSTS points at "
            f"{config.sftp_known_hosts!r}, which could not be read: {exc}"
        ) from exc


def _sftp_remote_path(config: BackupConfig, name: str) -> str:
    """The full path a part is intended to land at on the SFTP server.

    ``SNAPADMIN_BACKUP_SFTP_DIR`` is **relative to the SSH login directory**:
    it is handed to ``sftp.chdir()`` and the upload then targets the working
    directory by bare filename. A relative value therefore renders as
    ``<dir>/<name>`` and only an absolute one keeps its leading slash; the
    default ``"/"`` collapses to ``/<name>``.

    The fallback for the returned location and the failure message when the
    server does not report its working directory — :func:`store_remote_sftp`
    prefers ``sftp.getcwd()``, the directory the server actually resolved.
    """
    directory = config.sftp_dir.rstrip("/")
    return f"{directory}/{name}" if directory else f"/{name}"


def store_remote_sftp(dump: Path, config: BackupConfig) -> str:
    """Upload the dump to an offsite server over SSH/SFTP (encrypted transport).

    Authenticates with a private key (``SNAPADMIN_BACKUP_SFTP_KEY_FILE``) when set,
    otherwise with ``SNAPADMIN_BACKUP_SFTP_PASSWORD``. Requires the optional
    ``paramiko`` dependency — install ``django-snapadmin[backup]``.

    A host whose key is not already known is rejected rather than silently
    trusted, so an operator must pre-populate ``known_hosts`` for the SFTP
    target before offsite backups will work — e.g. ``ssh-keyscan -H
    offsite.example.com >> ~/.ssh/known_hosts`` during deployment, or a one-off
    ``ssh`` connection as the service user. This closes the man-in-the-middle
    window that a trust-on-first-use policy would leave open. **In a container,
    point ``SNAPADMIN_BACKUP_SFTP_KNOWN_HOSTS`` at the file instead** — the
    ``~`` in that recipe is resolved at run time, not at build time, and the two
    are often different users; see :func:`_load_sftp_host_keys`.

    ``SNAPADMIN_BACKUP_SFTP_DIR`` is relative to the SSH login directory — see
    :func:`_sftp_remote_path`, which is also what names the full target path in
    the failure message when an upload is refused.
    """
    if not config.sftp_host:
        raise BackupError("SNAPADMIN_BACKUP_SFTP_HOST is not configured.")
    try:
        import paramiko
    except ImportError as exc:  # pragma: no cover - optional dependency guard
        raise BackupError(
            "SFTP backups require paramiko — install django-snapadmin[backup]."
        ) from exc

    client = paramiko.SSHClient()
    _load_sftp_host_keys(client, config)
    # Reject unknown host keys instead of trust-on-first-use: silently accepting
    # any key on first connect would hand a man-in-the-middle a permanent foothold
    # on the offsite copy. The operator must pre-populate known_hosts.
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    connect_kwargs = {
        "hostname": config.sftp_host,
        "port": config.sftp_port,
        "username": config.sftp_user,
        # A hung offsite server must not block the worker forever.
        "timeout": 60,
    }
    if config.sftp_key_file:
        connect_kwargs["key_filename"] = config.sftp_key_file
    else:
        connect_kwargs["password"] = config.sftp_password
    client.connect(**connect_kwargs)
    try:
        sftp = client.open_sftp()
        created = False
        try:
            sftp.chdir(config.sftp_dir)
        except IOError:
            sftp.mkdir(config.sftp_dir)
            sftp.chdir(config.sftp_dir)
            created = True
        # Report where the server actually put us, not the configured string:
        # on a managed SFTP product the login directory can *be* the absolute
        # path, and a relative value then resolves one level too deep — which
        # only the resolved directory shows (#EXT2d).
        resolved = sftp.getcwd()
        remote_path = (
            posixpath.join(resolved, dump.name)
            if isinstance(resolved, str)
            else _sftp_remote_path(config, dump.name)
        )
        if created:
            logger.warning(
                "sftp_backup_dir_created",
                configured=config.sftp_dir,
                path=posixpath.dirname(remote_path),
                hint="SNAPADMIN_BACKUP_SFTP_DIR did not exist and was created. If "
                "that is not the directory you meant, the value resolves "
                "relative to the SSH login directory.",
            )
        try:
            sftp.put(str(dump), dump.name)
        except OSError as exc:
            # paramiko renders a refused upload as a bare IOError carrying only
            # the server's word for it ("Failure"), with no path — which reads
            # as an account-permissions problem rather than a wrong target
            # directory. Name where the dump was actually going.
            raise BackupError(
                f"Could not upload the backup to {remote_path!r} on "
                f"{config.sftp_host}: {exc}. SNAPADMIN_BACKUP_SFTP_DIR is "
                f"relative to the SSH login directory, so an absolute value "
                f"only works if the account is not restricted to a subtree "
                f"(or if the login directory is that path)."
            ) from exc
        # Retention on the remote end: timestamped names sort chronologically,
        # pruned per part prefix so media/env/manifest don't share db's budget.
        prefix = _part_prefix_for(dump.name)
        for name in _select_stale(_of_part(sftp.listdir(), prefix), config.retention):
            sftp.remove(name)
        sftp.close()
    finally:
        client.close()
    return f"sftp://{config.sftp_host}:{config.sftp_port}/{remote_path.lstrip('/')}"


# ─────────────────────────────────────────────────────────────────────────────
# S3 (and any S3-compatible object store) — #BKP1f
#
# One transport, five providers: AWS S3, MinIO, Backblaze B2, Hetzner Object
# Storage and Wasabi all speak the same S3 API, so SNAPADMIN_BACKUP_S3_ENDPOINT_URL
# is the only thing that changes between them. Hetzner Storage Box is a
# *different* product (SFTP/SCP/WebDAV) and is served by the existing sftp
# destination instead — see the module docstring.
# ─────────────────────────────────────────────────────────────────────────────


@functools.lru_cache(maxsize=1)
def _load_boto3() -> ModuleType:
    """Return the imported ``boto3`` package, imported lazily and cached.

    Mirrors ``crypto._load_pyrage()`` / ``exporting._load_openpyxl()``: the
    import is attempted only once the s3 destination is actually used, and
    ``ImportError`` becomes an actionable ``ImproperlyConfigured`` naming
    exactly what to install, instead of a bare ``ModuleNotFoundError``
    surfacing from inside a backup run.
    """
    try:
        import boto3
    except ImportError as exc:
        raise ImproperlyConfigured(
            "S3 backups need the boto3 library. Install it (`pip install django-snapadmin[s3]`)."
        ) from exc
    return boto3


def _s3_prefix(config: BackupConfig) -> str:
    """The configured key prefix, normalised to no leading slash and exactly
    one trailing slash when non-empty — so it composes with an object name by
    plain string concatenation, in both directions (building a key, and
    stripping a listed key back down to a bare name)."""
    prefix = config.s3_prefix.strip("/")
    return f"{prefix}/" if prefix else ""


def _s3_key(config: BackupConfig, name: str) -> str:
    return f"{_s3_prefix(config)}{name}"


def s3_ambient_credentials_likely() -> bool:
    """Best-effort, no-network signal that boto3's own credential chain might resolve.

    Checks the environment variables boto3's provider chain itself consults
    (including the ECS/IRSA markers a container role sets) plus the default
    shared-credentials-file location. Used by the startup system check
    (:data:`snapadmin.checks.check_backup_s3_configuration`) to decide
    whether a bucket configured with no explicit access key is plausibly
    still going to authenticate.

    Deliberately does **not** try to confirm a bare EC2 instance profile —
    that can only be confirmed with a call to the instance metadata service,
    which a synchronous system check must never make (it can hang for
    seconds on a host that is not on AWS at all). A host that relies purely
    on an instance profile with no other ambient signal will see the check's
    warning fire; its hint says so.
    """
    env_markers = (
        "AWS_ACCESS_KEY_ID",
        "AWS_PROFILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
        "AWS_WEB_IDENTITY_TOKEN_FILE",
        "AWS_ROLE_ARN",
    )
    if any(os.environ.get(name) for name in env_markers):
        return True
    return (Path.home() / ".aws" / "credentials").is_file()


def _s3_client(config: BackupConfig) -> Any:
    """Build a boto3 S3 client for `config`.

    When no explicit access key is configured, the client is built with no
    static credentials at all, so boto3's own provider chain resolves them —
    environment variables, a shared config file, or an IAM role / instance
    profile. Requiring a static key on AWS would be a downgrade from that.
    """
    boto3 = _load_boto3()
    kwargs: dict = {}
    if config.s3_region:
        kwargs["region_name"] = config.s3_region
    if config.s3_endpoint_url:
        kwargs["endpoint_url"] = config.s3_endpoint_url
    if config.s3_access_key_id:
        kwargs["aws_access_key_id"] = config.s3_access_key_id
        kwargs["aws_secret_access_key"] = config.s3_secret_access_key
    return boto3.client("s3", **kwargs)


def _s3_list_keys(client: Any, bucket: str, prefix: str) -> list[str]:
    """Every object key under `prefix`, paginated (list_objects_v2 caps at 1000/page)."""
    keys: list[str] = []
    kwargs: dict = {"Bucket": bucket, "Prefix": prefix}
    while True:
        response = client.list_objects_v2(**kwargs)
        keys.extend(obj["Key"] for obj in response.get("Contents", []))
        if not response.get("IsTruncated"):
            return keys
        kwargs["ContinuationToken"] = response["NextContinuationToken"]


def store_s3(dump: Path, config: BackupConfig) -> str:
    """Upload the dump to an S3-compatible bucket.

    ``upload_file`` is boto3's own managed transfer, not a single ``PUT`` —
    it multiparts automatically once an object crosses its default 8 MiB
    threshold, which a media bundle routinely does, so no multipart logic is
    hand-rolled here. Requires the optional ``boto3`` dependency — install
    ``django-snapadmin[s3]``.
    """
    if not config.s3_bucket:
        raise BackupError("SNAPADMIN_BACKUP_S3_BUCKET is not configured.")
    client = _s3_client(config)
    key = _s3_key(config, dump.name)
    try:
        client.upload_file(str(dump), config.s3_bucket, key)
    except Exception as exc:
        raise BackupError(f"Could not upload {dump.name!r} to S3: {exc}") from exc

    # Retention on the remote end: timestamped names sort chronologically,
    # pruned per part prefix so media/env/manifest don't share db's budget —
    # the same convention every other destination follows. A lifecycle rule
    # configured on the bucket itself is the better answer for a real
    # deployment; this is a fallback for providers/setups without one.
    part_prefix = f"{_s3_prefix(config)}{_part_prefix_for(dump.name)}"
    keys = _of_part(
        _s3_list_keys(client, config.s3_bucket, part_prefix),
        _part_prefix_for(dump.name),
        strip=_s3_prefix(config),
    )
    for stale in _select_stale(keys, config.retention):
        client.delete_object(Bucket=config.s3_bucket, Key=stale)
    return f"s3://{config.s3_bucket}/{key}"


_STORE_FUNCTIONS = {
    "local": store_local,
    "network": store_network,
    "remote": store_remote_ftp,
    "sftp": store_remote_sftp,
    "s3": store_s3,
}


# ─────────────────────────────────────────────────────────────────────────────
# Fetching — the restore-side mirror of the store functions above — #BKP1d
# ─────────────────────────────────────────────────────────────────────────────


def list_local(config: BackupConfig) -> list[str]:
    if not config.local_dir.is_dir():
        return []
    return sorted(p.name for p in config.local_dir.iterdir() if p.is_file())


def fetch_local(name: str, target_dir: Path, config: BackupConfig) -> Path:
    source = config.local_dir / name
    if not source.is_file():
        raise BackupError(f"{name!r} not found in {config.local_dir}.")
    target = target_dir / name
    if source != target:
        shutil.copy2(source, target)
    return target


def list_network(config: BackupConfig) -> list[str]:
    if not config.network_dir:
        raise BackupError("SNAPADMIN_BACKUP_NETWORK_DIR is not configured.")
    directory = Path(config.network_dir)
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir() if p.is_file())


def fetch_network(name: str, target_dir: Path, config: BackupConfig) -> Path:
    if not config.network_dir:
        raise BackupError("SNAPADMIN_BACKUP_NETWORK_DIR is not configured.")
    source = Path(config.network_dir) / name
    if not source.is_file():
        raise BackupError(f"{name!r} not found in {config.network_dir}.")
    target = target_dir / name
    shutil.copy2(source, target)
    return target


def list_remote_ftp(config: BackupConfig) -> list[str]:
    if not config.ftp_host:
        raise BackupError("SNAPADMIN_BACKUP_FTP_HOST is not configured.")
    ftp_class = ftplib.FTP_TLS if config.ftp_tls else ftplib.FTP
    ftp = ftp_class(timeout=60)
    ftp.connect(config.ftp_host, config.ftp_port)
    ftp.login(config.ftp_user, config.ftp_password)
    if config.ftp_tls:
        # ftp_class above is FTP_TLS exactly when this branch runs; plain FTP
        # has no prot_p (and would have nothing to protect).
        cast(ftplib.FTP_TLS, ftp).prot_p()
    try:
        try:
            ftp.cwd(config.ftp_dir)
        except ftplib.error_perm:
            return []
        return sorted(ftp.nlst())
    finally:
        ftp.quit()


def fetch_remote_ftp(name: str, target_dir: Path, config: BackupConfig) -> Path:
    if not config.ftp_host:
        raise BackupError("SNAPADMIN_BACKUP_FTP_HOST is not configured.")
    ftp_class = ftplib.FTP_TLS if config.ftp_tls else ftplib.FTP
    ftp = ftp_class(timeout=60)
    ftp.connect(config.ftp_host, config.ftp_port)
    ftp.login(config.ftp_user, config.ftp_password)
    if config.ftp_tls:
        # ftp_class above is FTP_TLS exactly when this branch runs; plain FTP
        # has no prot_p (and would have nothing to protect).
        cast(ftplib.FTP_TLS, ftp).prot_p()
    target = target_dir / name
    try:
        ftp.cwd(config.ftp_dir)
        with open(target, "wb") as fh:
            ftp.retrbinary(f"RETR {name}", fh.write)
    except ftplib.all_errors as exc:
        target.unlink(missing_ok=True)
        raise BackupError(f"Could not fetch {name!r} from FTP: {exc}") from exc
    finally:
        ftp.quit()
    return target


def list_remote_sftp(config: BackupConfig) -> list[str]:
    if not config.sftp_host:
        raise BackupError("SNAPADMIN_BACKUP_SFTP_HOST is not configured.")
    client, sftp = _connect_sftp(config)
    try:
        try:
            sftp.chdir(config.sftp_dir)
        except IOError:
            return []
        return sorted(sftp.listdir())
    finally:
        client.close()


def fetch_remote_sftp(name: str, target_dir: Path, config: BackupConfig) -> Path:
    if not config.sftp_host:
        raise BackupError("SNAPADMIN_BACKUP_SFTP_HOST is not configured.")
    client, sftp = _connect_sftp(config)
    target = target_dir / name
    try:
        sftp.chdir(config.sftp_dir)
        sftp.get(name, str(target))
    except OSError as exc:
        target.unlink(missing_ok=True)
        raise BackupError(f"Could not fetch {name!r} from SFTP: {exc}") from exc
    finally:
        client.close()
    return target


def _connect_sftp(config: BackupConfig) -> Any:
    """Shared connect step for the SFTP list/fetch pair above — same host-key
    verification policy as :func:`store_remote_sftp` (reject unknown keys) and
    the same ``SNAPADMIN_BACKUP_SFTP_KNOWN_HOSTS`` resolution. Restores read
    from the destination the backup wrote to, so the two halves have to agree
    about which ``known_hosts`` file is authoritative."""
    try:
        import paramiko
    except ImportError as exc:  # pragma: no cover - optional dependency guard
        raise BackupError(
            "SFTP backups require paramiko — install django-snapadmin[backup]."
        ) from exc

    client = paramiko.SSHClient()
    _load_sftp_host_keys(client, config)
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    connect_kwargs = {
        "hostname": config.sftp_host,
        "port": config.sftp_port,
        "username": config.sftp_user,
        "timeout": 60,
    }
    if config.sftp_key_file:
        connect_kwargs["key_filename"] = config.sftp_key_file
    else:
        connect_kwargs["password"] = config.sftp_password
    client.connect(**connect_kwargs)
    return client, client.open_sftp()


def list_s3(config: BackupConfig) -> list[str]:
    if not config.s3_bucket:
        raise BackupError("SNAPADMIN_BACKUP_S3_BUCKET is not configured.")
    client = _s3_client(config)
    prefix = _s3_prefix(config)
    keys = _s3_list_keys(client, config.s3_bucket, prefix)
    return sorted(key[len(prefix) :] for key in keys)


def fetch_s3(name: str, target_dir: Path, config: BackupConfig) -> Path:
    if not config.s3_bucket:
        raise BackupError("SNAPADMIN_BACKUP_S3_BUCKET is not configured.")
    client = _s3_client(config)
    key = _s3_key(config, name)
    target = target_dir / name
    try:
        client.download_file(config.s3_bucket, key, str(target))
    except Exception as exc:
        target.unlink(missing_ok=True)
        raise BackupError(f"Could not fetch {name!r} from S3: {exc}") from exc
    return target


LIST_FUNCTIONS = {
    "local": list_local,
    "network": list_network,
    "remote": list_remote_ftp,
    "sftp": list_remote_sftp,
    "s3": list_s3,
}

FETCH_FUNCTIONS = {
    "local": fetch_local,
    "network": fetch_network,
    "remote": fetch_remote_ftp,
    "sftp": fetch_remote_sftp,
    "s3": fetch_s3,
}


# ─────────────────────────────────────────────────────────────────────────────
# Scheduling state
# ─────────────────────────────────────────────────────────────────────────────


def _state_path(config: BackupConfig) -> Path:
    return config.local_dir / STATE_FILENAME


def _load_state(config: BackupConfig) -> dict:
    try:
        return json.loads(_state_path(config).read_text())
    except (OSError, ValueError):
        return {}


def _save_state(config: BackupConfig, state: dict) -> None:
    """Record when each destination last ran, tolerating a directory it cannot write.

    Symmetrical with :func:`_load_state`, which has always treated an unreadable
    state file as "no state". The state file is bookkeeping about the run, not
    the run: by the time it is written every destination has already succeeded or
    failed and been logged. Letting an ``OSError`` out of here ended a run whose
    real outcome was a wrong SFTP password with a ``PermissionError`` traceback
    about a mis-owned Docker volume instead — the same failure the operator was
    already told about, replaced by one they were not (#EXT1l).

    The cost of swallowing it is visible and safe: with no state on disk every
    destination reads as never run, so the next check repeats work rather than
    skipping it. That is worth an ``error`` log line, which is why this is not a
    silent pass.
    """
    try:
        config.local_dir.mkdir(parents=True, exist_ok=True)
        _state_path(config).write_text(json.dumps(state))
    except OSError as exc:
        logger.error(
            "backup_state_save_failed",
            path=str(_state_path(config)),
            error=str(exc),
        )


#: Fraction of a destination's own interval treated as tolerance before the
#: exact boundary. Without it, a destination becomes "not due" whenever the
#: check lands even slightly before the theoretical deadline — which happens
#: routinely, because ``last_run`` is the *actual* run time, not the ideal
#: schedule slot. For a daily destination checked by a beat entry that also
#: fires once a day, a run that completes even a few seconds later than the
#: previous day's ideal slot pushes the next check just under 24h since that
#: actual run, so it reads "not due" and the whole day is skipped; the day
#: after, ~48h have elapsed and it fires again — "every second day is
#: skipped", exactly as reported. A flat grace (e.g. "always allow an hour
#: early") would be safe for a daily/weekly destination but would defeat an
#: hourly one entirely, so the tolerance scales with the interval instead.
#: This is the "grace margin" of the two options considered for the fix (the
#: alternative, anchoring due windows to wall-clock slots instead of time
#: since the actual last run, removes drift entirely but is considerably more
#: code for a problem this margin already closes) — see #OPS2d.
DUE_GRACE_FRACTION = 0.02


def _is_due(last_run_iso: str | None, every_hours: int, now: datetime) -> bool:
    if not last_run_iso:
        return True
    last_run = datetime.fromisoformat(last_run_iso)
    threshold = timedelta(hours=every_hours) * (1 - DUE_GRACE_FRACTION)
    return now - last_run >= threshold


def _is_due_aligned(planned_iso: str | None, every_hours: int, now: datetime) -> bool:
    """The ``align_to_schedule`` window: measured from the planned slot.

    ``DUE_GRACE_FRACTION`` still applies. It solves a different problem —
    a check landing marginally early must not skip the window entirely
    (#OPS2d) — and anchoring the slot does nothing about that.
    """
    if not planned_iso:
        return True
    planned = datetime.fromisoformat(planned_iso)
    interval = timedelta(hours=every_hours)
    return now >= planned + interval - interval * DUE_GRACE_FRACTION


def _advance_slot(planned: datetime, every_hours: int, now: datetime) -> datetime:
    """The slot a run completing at ``now`` satisfies, as a multiple of the interval.

    Always the *slot*, never ``now``: that is the whole point of the mode. A run
    that finishes two minutes late still books the next window a clean interval
    after the slot it was for, so the backup hour stays where the operator put it
    instead of creeping forward by whatever each run happened to cost.

    Missed windows collapse into one. Three days of downtime advances straight to
    the most recent slot, so the queue drains with a single catch-up run rather
    than one run per day the process was gone. The floor of one step keeps the
    schedule moving when a run completes inside the grace window, marginally
    ahead of its own slot.
    """
    interval = timedelta(hours=every_hours)
    elapsed = (now + interval * DUE_GRACE_FRACTION) - planned
    return planned + interval * max(1, elapsed // interval)


def _state_times(entry: str | dict | None) -> tuple[str | None, str | None]:
    """``(last run, planned slot)`` from one destination's state entry.

    Two shapes are on disk in the wild, and both keep working whichever way the
    setting is flipped afterwards: a bare ISO string (every release before
    ``align_to_schedule``, and still what the default mode writes) and a
    ``{"last_run": ..., "planned": ...}`` dict. Turning the mode on against a
    legacy file anchors the schedule on the last actual run, which is the only
    honest answer available — there is no record of a planned slot to recover.
    """
    if isinstance(entry, dict):
        return entry.get("last_run"), entry.get("planned")
    return entry, entry


#: Per-destination interval settings, by destination name.
_INTERVAL_ATTRS: dict[str, str] = {
    "local": "local_every_hours",
    "network": "network_every_hours",
    "remote": "remote_every_hours",
    "sftp": "sftp_every_hours",
    "s3": "s3_every_hours",
}


def _next_state_entry(previous: str | dict | None, dest: str, config: BackupConfig) -> str | dict:
    """What to record for ``dest`` after a successful store.

    The default mode writes the bare ISO string every earlier release wrote, so
    a project that never enables alignment sees no change on disk and can move
    back to an older SnapAdmin without its schedule resetting. Alignment writes
    the pair, because the planned slot is exactly the thing the actual run time
    cannot reconstruct.
    """
    now = timezone.now()
    if not config.align_to_schedule:
        return now.isoformat()
    _, planned_iso = _state_times(previous)
    every_hours = getattr(config, _INTERVAL_ATTRS[dest])
    planned = (
        _advance_slot(datetime.fromisoformat(planned_iso), every_hours, now) if planned_iso else now
    )
    return {"last_run": now.isoformat(), "planned": planned.isoformat()}


def _active_destinations(config: BackupConfig) -> list[str]:
    active = ["local"]
    if config.network_dir:
        active.append("network")
    if config.ftp_host:
        active.append("remote")
    if config.sftp_host:
        active.append("sftp")
    if config.s3_bucket:
        active.append("s3")
    return active


#: State-file key for ``--ad-hoc`` runs, ``{destination: ISO time}``. Kept apart
#: from the per-destination entries, which alone decide what is due.
_AD_HOC_KEY = "ad_hoc"


def _last_backup_time(state: dict, dest: str) -> datetime | None:
    """The newest scheduled or ``--ad-hoc`` backup of ``dest``, if it ever had one."""
    last_run, _ = _state_times(state.get(dest))
    times = [
        datetime.fromisoformat(value)
        for value in (last_run, state.get(_AD_HOC_KEY, {}).get(dest))
        if value
    ]
    return max(times, default=None)


def _overdue_destinations(config: BackupConfig, due: list[str]) -> list[str]:
    """Destinations skipped as not due although their last backup is too old.

    Logs ``backup_overdue`` for each. "Too old" is older than the interval plus
    ``DUE_GRACE_FRACTION``; an ``--ad-hoc`` backup counts, being a real one. A
    destination that never succeeded has no schedule entry and is therefore due.
    """
    state = _load_state(config)
    now = timezone.now()
    overdue = []
    for dest in _active_destinations(config):
        if dest in due:
            continue
        last = _last_backup_time(state, dest)
        if last is None:
            continue
        every_hours = getattr(config, _INTERVAL_ATTRS[dest])
        age = now - last
        if age > timedelta(hours=every_hours) * (1 + DUE_GRACE_FRACTION):
            overdue.append(dest)
            logger.warning(
                "backup_overdue",
                destination=dest,
                age_hours=round(age.total_seconds() / 3600, 2),
                interval_hours=every_hours,
            )
    return overdue


def due_destinations(config: BackupConfig | None = None) -> list[str]:
    """Active destinations whose per-destination interval has elapsed."""
    config = config or get_backup_config()
    state = _load_state(config)
    now = timezone.now()
    intervals = {dest: getattr(config, attr) for dest, attr in _INTERVAL_ATTRS.items()}
    due = []
    for dest in _active_destinations(config):
        last_run, planned = _state_times(state.get(dest))
        if config.align_to_schedule:
            if _is_due_aligned(planned, intervals[dest], now):
                due.append(dest)
        elif _is_due(last_run, intervals[dest], now):
            due.append(dest)
    return due


# ─────────────────────────────────────────────────────────────────────────────
# Entry points
# ─────────────────────────────────────────────────────────────────────────────


def _log_backup_outcome(status: str, **fields: Any) -> None:
    """Log the shared outcome marker/level for ``snapadmin.run_db_backups``.

    See ``snapadmin/tasks.py``'s module docstring for the full convention
    (D1 in the round-3 decisions log): one of ``ok`` / ``partial`` / ``noop`` /
    ``disabled`` / a raise, so one monitoring rule covers every scheduled
    task. Logged here rather than in ``tasks.py`` because the raise path
    (every destination failed, or the dump could not be built at all) never
    reaches that task wrapper — the marker has to be emitted at the point of
    failure, so every path is logged from this one function for consistency.
    """
    marker = f"snapadmin_task_{status}"
    log = logger.error if status in ("partial", "failed") else logger.info
    log(marker, task="run_db_backups", **fields)


def run_backup(
    destinations: list[str],
    *,
    config: BackupConfig | None = None,
    ad_hoc: bool = False,
    label: str | None = None,
) -> dict:
    """Build one backup bundle and ship every part of it to the given destinations.

    Per-destination failures are logged and reported in the summary — one
    unreachable FTP server must not cancel the local copy. Only destinations
    that succeed on every part get their last-run time updated, so a failed
    one is retried in full on the next scheduler pass. With
    SNAPADMIN_BACKUP_INCLUDE at its default (["db"]), this ships exactly the
    db dump plus its manifest — the sole new artefact next to today's dump,
    the dump itself is byte-for-byte what create_db_dump()/
    create_encrypted_db_dump() has always produced.

    The return dict carries ``status`` (``"ok"`` / ``"partial"``) and
    ``failed`` (the destinations that failed, ``[]`` when none did) alongside
    the existing ``ran`` / ``dump`` / ``results`` keys, purely additive so
    every existing caller keeps working. **Every destination failing, or the
    dump/bundle itself failing to build, raises :class:`BackupError` instead
    of returning** — that total-failure case is the one a monitor watching
    Celery task status must be able to see, and a return value it can also
    read as "backed up" would defeat the point (#OPS2b).

    ``ad_hoc`` leaves the schedule alone: the run is noted under its own state
    key, so planned runs stay due when they were. ``label`` tags the database
    dump and manifest file names; an invalid one raises :class:`BackupError`.
    """
    config = config or get_backup_config()
    _run_label_segment(label)  # refuse a bad label before anything is written
    results: dict[str, str] = {}
    failed_destinations: list[str] = []

    staging = Path(tempfile.mkdtemp(prefix="snapadmin-backup-"))
    try:
        try:
            parts = build_backup_bundle(staging, config, run_label=label)
        except BackupError as exc:
            logger.error("db_backup_dump_failed", error=str(exc))
            _log_backup_outcome("failed", reason=str(exc))
            raise

        # The part named in the summary's "results" entry per destination —
        # "db" when present (matches every existing caller/test's expectation
        # of one location string), else the first shard's "db.<shard_name>"
        # when sharded, else whichever part actually shipped. The manifest
        # (built above, already covering every "db.*" entry) stays the
        # authoritative full list either way — this is a one-line summary,
        # not the whole picture, exactly like it already was for media/env.
        primary_part = next(
            (name for name in parts if name == "db" or name.startswith("db.")),
            next(iter(parts)),
        )

        state = _load_state(config)
        for dest in destinations:
            try:
                locations = {}
                for part_name, part_path in parts.items():
                    locations[part_name] = _STORE_FUNCTIONS[dest](part_path, config)
                    logger.info(
                        "db_backup_stored",
                        destination=dest,
                        part=part_name,
                        location=locations[part_name],
                    )
                if ad_hoc:
                    state.setdefault(_AD_HOC_KEY, {})[dest] = timezone.now().isoformat()
                else:
                    state[dest] = _next_state_entry(state.get(dest), dest, config)
                results[dest] = locations[primary_part]
            except Exception as exc:
                results[dest] = f"error: {exc}"
                failed_destinations.append(dest)
                logger.error("db_backup_store_failed", destination=dest, error=str(exc))
        _save_state(config, state)
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    if failed_destinations and len(failed_destinations) == len(destinations):
        _log_backup_outcome("failed", failed=failed_destinations)
        raise BackupError(
            f"All backup destinations failed: {', '.join(failed_destinations)} "
            f"(dump: {parts[primary_part].name})."
        )

    status = "partial" if failed_destinations else "ok"
    _log_backup_outcome(status, failed=failed_destinations)
    return {
        "ran": True,
        "dump": parts[primary_part].name,
        "results": results,
        "status": status,
        "failed": failed_destinations,
    }


def run_due_backups(*, label: str | None = None) -> dict:
    """Back up to every destination whose interval has elapsed (Beat/cron hook).

    The summary gains ``overdue: [destinations]`` when one was skipped as not due
    although its last backup is older than its interval.
    """
    config = get_backup_config()
    if not config.enabled:
        _log_backup_outcome("disabled")
        return {
            "ran": False,
            "reason": "disabled",
            "results": {},
            "status": "disabled",
            "failed": [],
        }
    due = due_destinations(config)
    overdue = _overdue_destinations(config, due)
    extra = {"overdue": overdue} if overdue else {}
    if not due:
        _log_backup_outcome("noop")
        return {
            "ran": False,
            "reason": "not_due",
            "results": {},
            "status": "noop",
            "failed": [],
            **extra,
        }
    return {**run_backup(due, config=config, label=label), **extra}
