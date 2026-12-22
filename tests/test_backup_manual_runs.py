"""
tests/test_backup_manual_runs.py

Overdue reporting of skipped runs, ``snapadmin_db_backup --ad-hoc`` (a manual run
must not shift the schedule) and ``--label``.
"""

import json
from datetime import timedelta
from io import StringIO
from unittest import mock

import pytest
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from snapadmin import backup
from snapadmin.diagnostics.backups import collect
from snapadmin.restore import list_bundles

pytestmark = pytest.mark.filterwarnings(
    "ignore:Overriding setting DATABASES can lead to unexpected behavior"
)


@pytest.fixture
def env(tmp_path):
    db_file = tmp_path / "db.sqlite3"
    db_file.write_bytes(b"payload")
    local = tmp_path / "backups"
    with override_settings(
        DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": str(db_file)}},
        SNAPADMIN_BACKUP_ENABLED=True,
        SNAPADMIN_BACKUP_LOCAL_DIR=str(local),
        SNAPADMIN_BACKUP_LOCAL_EVERY_HOURS=24,
        SNAPADMIN_BACKUP_NETWORK_DIR=str(tmp_path / "network"),
        SNAPADMIN_BACKUP_NETWORK_EVERY_HOURS=24,
    ):
        yield local


def _write_state(local, state):
    local.mkdir(parents=True, exist_ok=True)
    (local / backup.STATE_FILENAME).write_text(json.dumps(state))


def _read_state(local):
    return json.loads((local / backup.STATE_FILENAME).read_text())


def _entry(last_hours_ago, planned_hours_ago):
    now = timezone.now()
    return {
        "last_run": (now - timedelta(hours=last_hours_ago)).isoformat(),
        "planned": (now - timedelta(hours=planned_hours_ago)).isoformat(),
    }


def _names(directory, pattern="snapadmin-db-*"):
    return sorted(path.name for path in directory.glob(pattern))


class TestOverdue:
    @pytest.fixture(autouse=True)
    def _aligned(self, settings):
        settings.SNAPADMIN_BACKUP_ALIGN_TO_SCHEDULE = True

    def test_skipped_although_overdue_warns_and_names_the_destination(self, env):
        _write_state(env, {"local": _entry(40, 1), "network": _entry(1, 1)})
        with mock.patch.object(backup.logger, "warning") as warning:
            summary = backup.run_due_backups()
        assert summary == {
            "ran": False,
            "reason": "not_due",
            "results": {},
            "status": "noop",
            "failed": [],
            "overdue": ["local"],
        }
        warning.assert_called_once()
        assert warning.call_args.args == ("backup_overdue",)
        assert warning.call_args.kwargs["destination"] == "local"
        assert warning.call_args.kwargs["age_hours"] == pytest.approx(40, abs=0.1)
        assert warning.call_args.kwargs["interval_hours"] == 24

    def test_next_slot_not_reached_is_silent(self, env):
        _write_state(env, {"local": _entry(23, 23), "network": _entry(1, 1)})
        with mock.patch.object(backup.logger, "warning") as warning:
            summary = backup.run_due_backups()
        assert "overdue" not in summary
        warning.assert_not_called()

    def test_skipped_destination_is_reported_when_another_one_runs(self, env):
        _write_state(env, {"local": _entry(40, 1)})
        summary = backup.run_due_backups()
        assert list(summary["results"]) == ["network"]
        assert summary["overdue"] == ["local"]

    def test_never_succeeded_is_attempted_not_reported(self, env):
        summary = backup.run_due_backups()
        assert summary["ran"] is True
        assert "overdue" not in summary

    def test_state_without_a_success_is_not_reported(self, env):
        planned = _entry(1, 1)["planned"]
        _write_state(env, {"local": {"planned": planned}, "network": {"planned": planned}})
        assert "overdue" not in backup.run_due_backups()

    def test_a_recent_ad_hoc_backup_counts_for_the_age(self, env):
        recent = timezone.now().isoformat()
        _write_state(
            env,
            {"local": _entry(40, 1), "network": _entry(1, 1), "ad_hoc": {"local": recent}},
        )
        assert "overdue" not in backup.run_due_backups()


class TestAdHoc:
    @pytest.mark.parametrize("aligned", [False, True])
    def test_schedule_state_is_untouched(self, env, aligned):
        state = {"local": _entry(30, 30), "network": _entry(30, 30)}
        _write_state(env, state)
        with override_settings(SNAPADMIN_BACKUP_ALIGN_TO_SCHEDULE=aligned):
            call_command("snapadmin_db_backup", "--ad-hoc", stdout=StringIO())
            written = _read_state(env)
            assert backup.due_destinations() == ["local", "network"]
        assert {dest: written[dest] for dest in ("local", "network")} == state
        assert sorted(written["ad_hoc"]) == ["local", "network"]
        assert len(_names(env)) == 1

    def test_with_destination_only_that_one(self, env):
        call_command(
            "snapadmin_db_backup", "--ad-hoc", "--destination", "local", stdout=StringIO()
        )
        assert list(_read_state(env)) == ["ad_hoc"]
        assert list(_read_state(env)["ad_hoc"]) == ["local"]
        assert backup.due_destinations() == ["local", "network"]

    def test_without_the_flag_the_state_advances_as_before(self, env):
        call_command("snapadmin_db_backup", "--force", stdout=StringIO())
        assert sorted(_read_state(env)) == ["local", "network"]

    def test_diagnostics_report_the_ad_hoc_run(self, env):
        assert "last_ad_hoc" not in collect(verbose=False)
        call_command(
            "snapadmin_db_backup", "--ad-hoc", "--destination", "local", stdout=StringIO()
        )
        data = collect(verbose=False)
        assert data["last_run"]["local"] is None
        assert data["last_ad_hoc"]["local"]


class TestLabel:
    def test_dump_and_manifest_carry_the_label(self, env):
        call_command(
            "snapadmin_db_backup",
            "--destination",
            "local",
            "--label",
            "pre-deploy_1.2",
            stdout=StringIO(),
        )
        (dump,) = _names(env)
        assert dump.startswith("snapadmin-db-+pre-deploy_1.2+")
        (manifest,) = list_bundles(None, backup.get_backup_config())
        assert manifest.startswith("snapadmin-manifest-+pre-deploy_1.2+")
        data = json.loads((env / manifest).read_text())
        assert data["parts"]["db"]["filename"] == dump
        out = StringIO()
        call_command("snapadmin_restore", manifest, stdout=out)
        assert "Dry run" in out.getvalue()

    def test_label_works_on_a_scheduled_run(self, env):
        call_command("snapadmin_db_backup", "--label", "nightly", stdout=StringIO())
        assert _names(env)[0].startswith("snapadmin-db-+nightly+")

    def test_encrypted_dump_carries_the_label(self, env, tmp_path):
        from snapadmin import crypto

        identity = crypto._load_pyrage().x25519.Identity.generate()
        with override_settings(SNAPADMIN_BACKUP_AGE_RECIPIENTS=[str(identity.to_public())]):
            out = backup.create_encrypted_db_dump(
                tmp_path / "out", backup.get_backup_config(), run_label="x"
            )
        assert out.name.startswith("snapadmin-db-+x+")

    @pytest.mark.parametrize(
        "label",
        ["", ".x", "-x", "a" * 41, "a/b", "a b", "a+b", "x\n", "20260101-000000.x"],
    )
    def test_invalid_labels_are_refused_before_anything_is_written(self, env, label):
        with pytest.raises(CommandError, match="label"):
            call_command("snapadmin_db_backup", f"--label={label}", "--force", stdout=StringIO())
        assert not env.exists()

    def test_forty_characters_are_allowed(self, env):
        call_command(
            "snapadmin_db_backup", "--destination", "local", "--label", "a" * 40, stdout=StringIO()
        )
        assert len(_names(env)) == 1

    @override_settings(SNAPADMIN_BACKUP_KEEP=2)
    def test_labelled_files_share_retention_in_time_order(self, env):
        env.mkdir(parents=True)
        for name in (
            "snapadmin-db-20200101-000000.sqlite3.gz",
            "snapadmin-db-+old+20200102-000000.sqlite3.gz",
            "snapadmin-db-20200103-000000.sqlite3.gz",
            "snapadmin-db-shard_1-20200101-000000.sqlite3.gz",
            "snapadmin-db-shard_1-+old+20190101-000000.sqlite3.gz",
        ):
            (env / name).write_bytes(b"x")
        call_command(
            "snapadmin_db_backup", "--destination", "local", "--label", "shard_1", stdout=StringIO()
        )
        names = _names(env)
        assert "snapadmin-db-20200103-000000.sqlite3.gz" in names
        assert "snapadmin-db-20200101-000000.sqlite3.gz" not in names
        assert "snapadmin-db-+old+20200102-000000.sqlite3.gz" not in names
        assert any(name.startswith("snapadmin-db-+shard_1+") for name in names)
        assert len([n for n in names if n.startswith("snapadmin-db-shard_1-")]) == 2

    def test_tiers_and_listing_order_follow_time_not_the_label(self, env):
        names = [
            "snapadmin-manifest-+z+20200101-000000.json",
            "snapadmin-manifest-20200102-000000.json",
            "snapadmin-manifest-+a+20200103-000000.json",
        ]
        env.mkdir(parents=True)
        for name in names:
            (env / name).write_text("{}")
        assert list_bundles(None, backup.get_backup_config()) == names
        stale = backup._select_stale(names, backup._RetentionPolicy(1, keep_daily=2))
        assert stale == names[:1]

    def test_a_shard_label_and_a_user_label_stay_apart(self, env, tmp_path):
        shard = backup.create_db_dump(tmp_path / "o", label="shard_1", run_label="pre")
        assert backup._part_prefix_for(shard.name) == "snapadmin-db-shard_1-"
        plain = backup.create_db_dump(tmp_path / "o", run_label="shard_1")
        assert backup._part_prefix_for(plain.name) == "snapadmin-db-"
