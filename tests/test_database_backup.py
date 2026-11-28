"""Unit tests for the server-side database backup workflow."""
from contextlib import contextmanager
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

import database as db


def test_pg_dump_connection_removes_password_from_uri():
    connection, password = db._pg_dump_connection(
        'postgresql://portal%20user:secret%2Fvalue@db.example.com:6543/postgres?sslmode=require'
    )

    assert connection == 'postgresql://portal%20user@db.example.com:6543/postgres?sslmode=require'
    assert password == 'secret/value'


def test_backup_database_writes_private_schema_dump(monkeypatch):
    @contextmanager
    def fake_connection():
        yield object()

    def fake_run(command, **kwargs):
        assert '--schema=qc_portal' in command
        assert all('secret-password' not in arg for arg in command)
        assert kwargs['env']['PGPASSWORD'] == 'secret-password'
        return subprocess.CompletedProcess(command, 0, '', '')

    backup_directory = Path('C:/DatabaseBackups/CTA')
    monkeypatch.setattr(db, 'connection', fake_connection)
    monkeypatch.setattr(db, 'require', lambda connection, actor, roles: {'role': 'Admin'})
    monkeypatch.setattr(db, 'database_url', lambda: 'postgresql://postgres:secret-password@db.example.com/postgres')
    monkeypatch.setattr(db, 'backup_directory', lambda: backup_directory)
    monkeypatch.setattr(db.shutil, 'which', lambda name: '/tools/pg_dump')
    monkeypatch.setattr(db.subprocess, 'run', fake_run)
    monkeypatch.setattr(Path, 'mkdir', lambda *args, **kwargs: None)
    monkeypatch.setattr(Path, 'is_file', lambda path: True)
    monkeypatch.setattr(Path, 'stat', lambda path: SimpleNamespace(st_size=1))

    backup = db.backup_database(1)

    assert backup.parent == backup_directory
    assert backup.suffix == '.dump'


def test_backup_database_rejects_non_admin(monkeypatch):
    @contextmanager
    def fake_connection():
        yield object()

    monkeypatch.setattr(db, 'connection', fake_connection)
    monkeypatch.setattr(
        db, 'require', lambda connection, actor, roles: (_ for _ in ()).throw(ValueError('Access denied.'))
    )

    with pytest.raises(ValueError, match='Access denied'):
        db.backup_database(2)
