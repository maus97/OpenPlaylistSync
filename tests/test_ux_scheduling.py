"""A slow pair cannot always take the first preparation slot."""

from datetime import UTC, datetime, timedelta

from cryptography.fernet import Fernet
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from ops import main
from ops.config import Settings
from ops.db import Base
from ops.models import ProviderAccount, SyncPair


def test_cycle_budget_defers_other_pairs_and_oldest_unchecked_runs_first(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'fairness.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    config = Settings(
        scheduler_enabled=True,
        scheduler_cycle_budget_seconds=1,
        credential_encryption_key=Fernet.generate_key().decode(),
    )
    with factory() as session:
        account = ProviderAccount(provider_name="spotify", external_account_id="synthetic")
        session.add(account)
        session.flush()
        for i in range(3):
            session.add(
                SyncPair(
                    source_account_id=account.id,
                    target_account_id=account.id,
                    source_playlist_id=str(i),
                    target_playlist_id="following",
                )
            )
        session.commit()
    elapsed = [0.0]
    calls = []
    monkeypatch.setattr(main, "SessionLocal", factory)
    monkeypatch.setattr(main, "load_app_settings", lambda _: config)
    monkeypatch.setattr(main.time, "monotonic", lambda: elapsed[0])

    def evaluate(coordinator, pair):
        pair.automatic_checked_at = datetime.now(UTC)
        pair.automatic_next_at = datetime.now(UTC) + timedelta(minutes=10)
        coordinator.session.commit()
        calls.append(pair.id)
        elapsed[0] += 2.0
        return "synthetic read completed"

    monkeypatch.setattr(main, "evaluate_pair", evaluate)
    assert main.run_scheduled_sync()
    assert calls == [1]
    assert main.run_scheduled_sync()
    assert calls == [1, 2]
    assert main.run_scheduled_sync()
    assert calls == [1, 2, 3]
    with factory() as session:
        assert all(session.get(SyncPair, i).automatic_lock_token is None for i in (1, 2, 3))
    engine.dispose()
