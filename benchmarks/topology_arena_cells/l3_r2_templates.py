"""L3 Regime R2 bug-fix files and oracle tests (standard and difficulty 5)."""

from __future__ import annotations

import textwrap


def _r2_files(bugs: set[str], max_tx_amount: int) -> dict[str, str]:
    snapshot_body = (
        "        return self"
        if "models_snapshot_shallow" in bugs
        else "        return Account(self.account_id, self.balance, self.reserved, self.version)"
    )
    models_py = textwrap.dedent(f'''\
        """R2 transactional ledger models."""

        from __future__ import annotations

        from dataclasses import dataclass


        @dataclass
        class Account:
            account_id: str
            balance: int
            reserved: int = 0
            version: int = 0

            @property
            def available(self) -> int:
                return self.balance - self.reserved

            def snapshot(self) -> Account:
        {snapshot_body}


        @dataclass
        class Transaction:
            tx_id: str
            src: str
            dst: str
            amount: int
            kind: str = "transfer"
    ''')

    if "ledger_debit_sign" in bugs:
        debit_body = "        acct.balance += amount"
    else:
        debit_body = "        acct.balance -= amount\n        acct.version += 1"
    ledger_py = (
        '"""R2 transactional ledger store."""\n\n'
        "from __future__ import annotations\n\n"
        "from models import Account\n\n\n"
        "class Ledger:\n"
        "    def __init__(self) -> None:\n"
        "        self._accounts: dict[str, Account] = {}\n\n"
        "    def create_account(self, account_id: str, initial_balance: int = 0) -> Account:\n"
        "        if account_id in self._accounts:\n"
        '            raise ValueError(f"account already exists: {account_id}")\n'
        "        acct = Account(account_id=account_id, balance=int(initial_balance), reserved=0, version=0)\n"
        "        self._accounts[account_id] = acct\n"
        "        return acct\n\n"
        "    def get_account(self, account_id: str) -> Account:\n"
        "        if account_id not in self._accounts:\n"
        '            raise KeyError(f"unknown account: {account_id}")\n'
        "        return self._accounts[account_id]\n\n"
        "    def apply_debit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        f"{debit_body}\n\n"
        "    def apply_credit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        acct.balance += amount\n"
        "        acct.version += 1\n\n"
        "    def reserve(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0:\n"
        '            raise ValueError("reserve amount must be positive")\n'
        "        if acct.available < amount:\n"
        '            raise ValueError("insufficient available balance to reserve")\n'
        "        acct.reserved += amount\n"
        "        acct.version += 1\n\n"
        "    def release_reservation(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0 or amount > acct.reserved:\n"
        '            raise ValueError("invalid reservation release amount")\n'
        "        acct.reserved -= amount\n"
        "        acct.version += 1\n\n"
        "    def snapshot_all(self) -> dict[str, Account]:\n"
        "        return {aid: acct.snapshot() for aid, acct in self._accounts.items()}\n\n"
        "    def restore_snapshot(self, snapshot: dict[str, Account]) -> None:\n"
        "        self._accounts = {aid: acct.snapshot() for aid, acct in snapshot.items()}\n"
    )

    limit_op = ">=" if "validator_limit_off_by_one" in bugs else ">"
    bal_expr = "src.balance" if "validator_ignores_reserved" in bugs else "src.available"
    validator_py = textwrap.dedent(f'''\
        """R2 transaction validator."""

        from __future__ import annotations

        from ledger import Ledger
        from models import Transaction

        MAX_TX_AMOUNT = {max_tx_amount!r}


        class Validator:
            def __init__(self, max_tx_amount: int = MAX_TX_AMOUNT, allow_overdraft: bool = False) -> None:
                self.max_tx_amount = int(max_tx_amount)
                self.allow_overdraft = bool(allow_overdraft)

            def validate_transaction(self, ledger: Ledger, tx: Transaction) -> None:
                if tx.amount <= 0:
                    raise ValueError("transaction amount must be positive")
                if tx.src == tx.dst:
                    raise ValueError("self-transfer is not allowed")
                if tx.amount {limit_op} self.max_tx_amount:
                    raise ValueError("transaction exceeds max_tx_amount")
                src = ledger.get_account(tx.src)
                ledger.get_account(tx.dst)
                if not self.allow_overdraft and {bal_expr} < tx.amount:
                    raise ValueError("insufficient funds")
    ''')

    if "cache_ignores_version" in bugs:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        return entry[1]"
        )
    else:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        cached_version, value = entry\n"
            "        if cached_version != current_version:\n"
            "            return None\n"
            "        return value"
        )
    cache_py = (
        '"""R2 versioned balance cache."""\n\n'
        "from __future__ import annotations\n\n\n"
        "class BalanceCache:\n"
        "    def __init__(self) -> None:\n"
        "        self._store: dict[str, tuple[int, int]] = {}\n\n"
        "    def get(self, account_id: str, current_version: int) -> int | None:\n"
        f"{cache_get_body}\n\n"
        "    def put(self, account_id: str, version: int, available: int) -> None:\n"
        "        self._store[account_id] = (int(version), int(available))\n\n"
        "    def invalidate(self, account_id: str) -> None:\n"
        "        self._store.pop(account_id, None)\n\n"
        "    def clear(self) -> None:\n"
        "        self._store.clear()\n"
    )

    if "engine_batch_no_rollback" in bugs:
        batch_body = (
            "        for tx in txs:\n"
            "            self.execute(tx)"
        )
    else:
        batch_body = (
            "        snap = self.ledger.snapshot_all()\n"
            "        try:\n"
            "            for tx in txs:\n"
            "                self.execute(tx)\n"
            "        except Exception:\n"
            "            self.ledger.restore_snapshot(snap)\n"
            "            self.cache.clear()\n"
            "            raise"
        )
    engine_py = (
        '"""R2 transaction engine coordinating ledger, validator, and cache."""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Sequence\n\n"
        "from cache import BalanceCache\n"
        "from ledger import Ledger\n"
        "from models import Transaction\n"
        "from validator import Validator\n\n\n"
        "class TransactionEngine:\n"
        "    def __init__(self, ledger: Ledger, validator: Validator, cache: BalanceCache) -> None:\n"
        "        self.ledger = ledger\n"
        "        self.validator = validator\n"
        "        self.cache = cache\n\n"
        "    def execute(self, tx: Transaction) -> None:\n"
        "        self.validator.validate_transaction(self.ledger, tx)\n"
        "        self.ledger.apply_debit(tx.src, tx.amount)\n"
        "        self.ledger.apply_credit(tx.dst, tx.amount)\n"
        "        self.cache.invalidate(tx.src)\n"
        "        self.cache.invalidate(tx.dst)\n\n"
        "    def execute_batch(self, txs: Sequence[Transaction]) -> None:\n"
        f"{batch_body}\n\n"
        "    def get_available(self, account_id: str) -> int:\n"
        "        acct = self.ledger.get_account(account_id)\n"
        "        cached = self.cache.get(account_id, acct.version)\n"
        "        if cached is not None:\n"
        "            return cached\n"
        "        avail = acct.available\n"
        "        self.cache.put(account_id, acct.version, avail)\n"
        "        return avail\n"
    )

    return {
        "models.py": models_py,
        "ledger.py": ledger_py,
        "validator.py": validator_py,
        "cache.py": cache_py,
        "engine.py": engine_py,
    }


def _r2_oracle_tests(max_tx_amount: int, initial_balance: int, accts: tuple[str, str, str]) -> str:
    a, b, c = accts
    half = max(50, max_tx_amount // 2)
    return textwrap.dedent(f'''\
        import unittest
        from cache import BalanceCache
        from ledger import Ledger
        from models import Transaction
        from validator import Validator
        from engine import TransactionEngine


        class TestR2LedgerSuite(unittest.TestCase):
            def _make_engine(self):
                ledger = Ledger()
                ledger.create_account({a!r}, {initial_balance})
                ledger.create_account({b!r}, 100)
                ledger.create_account({c!r}, 0)
                validator = Validator(max_tx_amount={max_tx_amount})
                cache = BalanceCache()
                return TransactionEngine(ledger, validator, cache)

            def test_snapshot_isolation(self):
                eng = self._make_engine()
                acct = eng.ledger.get_account({a!r})
                snap = acct.snapshot()
                eng.ledger.apply_debit({a!r}, 100)
                self.assertEqual(snap.balance, {initial_balance})
                self.assertEqual(snap.version, 0)

            def test_debit_sign_and_version_bump(self):
                eng = self._make_engine()
                eng.execute(Transaction("t1", {a!r}, {b!r}, {half}))
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance - half})
                self.assertEqual(eng.ledger.get_account({a!r}).version, 1)
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + half})
                self.assertEqual(eng.ledger.get_account({b!r}).version, 1)

            def test_validator_limit_inclusive(self):
                eng = self._make_engine()
                eng.execute(Transaction("t_exact", {a!r}, {b!r}, {max_tx_amount}))
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + max_tx_amount})
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_over", {a!r}, {b!r}, {max_tx_amount + 1}))

            def test_validator_respects_reservations(self):
                eng = self._make_engine()
                eng.ledger.reserve({a!r}, {initial_balance - 50})
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_res", {a!r}, {b!r}, 60))
                eng.execute(Transaction("t_ok", {a!r}, {b!r}, 50))
                self.assertEqual(eng.ledger.get_account({a!r}).available, 0)

            def test_cache_version_invalidation(self):
                cache = BalanceCache()
                cache.put({a!r}, version=0, available={initial_balance})
                self.assertEqual(cache.get({a!r}, current_version=0), {initial_balance})
                self.assertIsNone(cache.get({a!r}, current_version=1))

            def test_batch_atomic_rollback(self):
                eng = self._make_engine()
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                with self.assertRaises(ValueError):
                    eng.execute_batch([
                        Transaction("b1", {a!r}, {b!r}, {half}),
                        Transaction("b2", {a!r}, {c!r}, {max_tx_amount + 100}),
                    ])
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance})
                self.assertEqual(eng.ledger.get_account({b!r}).balance, 100)
                self.assertEqual(eng.ledger.get_account({c!r}).balance, 0)
                self.assertEqual(eng.get_available({a!r}), {initial_balance})


        if __name__ == "__main__":
            unittest.main()
    ''')


def _r2_files_d5(bugs: set[str], max_tx_amount: int) -> dict[str, str]:
    snapshot_body = (
        "        return self"
        if "models_snapshot_shallow" in bugs
        else "        return Account(self.account_id, self.balance, self.reserved, self.version)"
    )
    models_py = textwrap.dedent(f'''\
        """R2 transactional ledger models (difficulty=5).

        Transaction supports an optional non-negative fee charged to the sender
        in addition to amount and credited to Ledger.fee_pool.
        """

        from __future__ import annotations

        from dataclasses import dataclass


        @dataclass
        class Account:
            account_id: str
            balance: int
            reserved: int = 0
            version: int = 0

            @property
            def available(self) -> int:
                return self.balance - self.reserved

            def snapshot(self) -> Account:
        {snapshot_body}


        @dataclass
        class Transaction:
            tx_id: str
            src: str
            dst: str
            amount: int
            kind: str = "transfer"
            fee: int = 0
    ''')

    if "ledger_debit_sign" in bugs:
        debit_body = "        acct.balance += amount"
    else:
        debit_body = "        acct.balance -= amount\n        acct.version += 1"
    if bugs:
        snap_fee_body = "        return ({aid: acct.snapshot() for aid, acct in self._accounts.items()}, 0)"
        restore_fee_body = "        self._accounts = {aid: acct.snapshot() for aid, acct in snapshot[0].items()}"
    else:
        snap_fee_body = (
            "        return ({aid: acct.snapshot() for aid, acct in self._accounts.items()}, self.fee_pool)"
        )
        restore_fee_body = (
            "        self._accounts = {aid: acct.snapshot() for aid, acct in snapshot[0].items()}\n"
            "        self.fee_pool = int(snapshot[1])"
        )
    ledger_py = (
        '"""R2 transactional ledger store (difficulty=5).\n\n'
        "Maintains accounts and a conserved fee_pool. total_supply() equals\n"
        "sum(account.balance for all accounts) + fee_pool.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "from models import Account\n\n\n"
        "class Ledger:\n"
        "    def __init__(self) -> None:\n"
        "        self._accounts: dict[str, Account] = {}\n"
        "        self.fee_pool: int = 0\n\n"
        "    def create_account(self, account_id: str, initial_balance: int = 0) -> Account:\n"
        "        if account_id in self._accounts:\n"
        '            raise ValueError(f"account already exists: {account_id}")\n'
        "        acct = Account(account_id=account_id, balance=int(initial_balance), reserved=0, version=0)\n"
        "        self._accounts[account_id] = acct\n"
        "        return acct\n\n"
        "    def get_account(self, account_id: str) -> Account:\n"
        "        if account_id not in self._accounts:\n"
        '            raise KeyError(f"unknown account: {account_id}")\n'
        "        return self._accounts[account_id]\n\n"
        "    def apply_debit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        f"{debit_body}\n\n"
        "    def apply_credit(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        acct.balance += amount\n"
        "        acct.version += 1\n\n"
        "    def collect_fee(self, fee: int) -> None:\n"
        "        if fee < 0:\n"
        '            raise ValueError("fee must be non-negative")\n'
        "        self.fee_pool += int(fee)\n\n"
        "    def total_supply(self) -> int:\n"
        "        return sum(acct.balance for acct in self._accounts.values()) + self.fee_pool\n\n"
        "    def reserve(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0:\n"
        '            raise ValueError("reserve amount must be positive")\n'
        "        if acct.available < amount:\n"
        '            raise ValueError("insufficient available balance to reserve")\n'
        "        acct.reserved += amount\n"
        "        acct.version += 1\n\n"
        "    def release_reservation(self, account_id: str, amount: int) -> None:\n"
        "        acct = self.get_account(account_id)\n"
        "        if amount <= 0 or amount > acct.reserved:\n"
        '            raise ValueError("invalid reservation release amount")\n'
        "        acct.reserved -= amount\n"
        "        acct.version += 1\n\n"
        "    def snapshot_all(self) -> tuple[dict[str, Account], int]:\n"
        f"{snap_fee_body}\n\n"
        "    def restore_snapshot(self, snapshot: tuple[dict[str, Account], int]) -> None:\n"
        f"{restore_fee_body}\n"
    )

    limit_op = ">=" if "validator_limit_off_by_one" in bugs else ">"
    bal_expr = "src.balance" if "validator_ignores_reserved" in bugs else "src.available"
    required_expr = "tx.amount" if bugs else "(tx.amount + tx.fee)"
    validator_py = textwrap.dedent(f'''\
        """R2 transaction validator (difficulty=5).

        Validates amount > 0, fee >= 0, distinct accounts, amount <= max_tx_amount
        (inclusive), and available balance >= amount + fee when overdraft is disabled.
        """

        from __future__ import annotations

        from ledger import Ledger
        from models import Transaction

        MAX_TX_AMOUNT = {max_tx_amount!r}


        class Validator:
            def __init__(self, max_tx_amount: int = MAX_TX_AMOUNT, allow_overdraft: bool = False) -> None:
                self.max_tx_amount = int(max_tx_amount)
                self.allow_overdraft = bool(allow_overdraft)

            def validate_transaction(self, ledger: Ledger, tx: Transaction) -> None:
                if tx.amount <= 0:
                    raise ValueError("transaction amount must be positive")
                if tx.fee < 0:
                    raise ValueError("transaction fee must be non-negative")
                if tx.src == tx.dst:
                    raise ValueError("self-transfer is not allowed")
                if tx.amount {limit_op} self.max_tx_amount:
                    raise ValueError("transaction exceeds max_tx_amount")
                src = ledger.get_account(tx.src)
                ledger.get_account(tx.dst)
                if not self.allow_overdraft and {bal_expr} < {required_expr}:
                    raise ValueError("insufficient funds")
    ''')

    if "cache_ignores_version" in bugs:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        return entry[1]"
        )
    else:
        cache_get_body = (
            "        entry = self._store.get(account_id)\n"
            "        if entry is None:\n"
            "            return None\n"
            "        cached_version, value = entry\n"
            "        if cached_version != current_version:\n"
            "            return None\n"
            "        return value"
        )
    cache_py = (
        '"""R2 versioned balance cache (difficulty=5).\n\n'
        "Returns cached available balance only when cached_version == current_version.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n\n"
        "class BalanceCache:\n"
        "    def __init__(self) -> None:\n"
        "        self._store: dict[str, tuple[int, int]] = {}\n\n"
        "    def get(self, account_id: str, current_version: int) -> int | None:\n"
        f"{cache_get_body}\n\n"
        "    def put(self, account_id: str, version: int, available: int) -> None:\n"
        "        self._store[account_id] = (int(version), int(available))\n\n"
        "    def invalidate(self, account_id: str) -> None:\n"
        "        self._store.pop(account_id, None)\n\n"
        "    def clear(self) -> None:\n"
        "        self._store.clear()\n"
    )

    if bugs:
        exec_body = (
            "        if tx.tx_id in self._seen_keys:\n"
            "            return False\n"
            "        self.validator.validate_transaction(self.ledger, tx)\n"
            "        self.ledger.apply_debit(tx.src, tx.amount)\n"
            "        self.ledger.apply_credit(tx.dst, tx.amount)\n"
            "        self.cache.invalidate(tx.src)\n"
            "        self.cache.invalidate(tx.dst)\n"
            "        self._seen_keys.add(tx.tx_id)\n"
            "        return True"
        )
    else:
        exec_body = (
            "        key = (tx.src, tx.tx_id)\n"
            "        if key in self._seen_keys:\n"
            "            return False\n"
            "        self.validator.validate_transaction(self.ledger, tx)\n"
            "        self.ledger.apply_debit(tx.src, tx.amount + tx.fee)\n"
            "        self.ledger.apply_credit(tx.dst, tx.amount)\n"
            "        if tx.fee > 0:\n"
            "            self.ledger.collect_fee(tx.fee)\n"
            "        self.cache.invalidate(tx.src)\n"
            "        self.cache.invalidate(tx.dst)\n"
            "        self._seen_keys.add(key)\n"
            "        return True"
        )

    if "engine_batch_no_rollback" in bugs:
        batch_body = (
            "        for tx in txs:\n"
            "            self.execute(tx)"
        )
    else:
        batch_body = (
            "        snap = self.ledger.snapshot_all()\n"
            "        seen_snap = set(self._seen_keys)\n"
            "        try:\n"
            "            for tx in txs:\n"
            "                self.execute(tx)\n"
            "        except Exception:\n"
            "            self.ledger.restore_snapshot(snap)\n"
            "            self._seen_keys = seen_snap\n"
            "            self.cache.clear()\n"
            "            raise"
        )

    engine_py = (
        '"""R2 transaction engine coordinating ledger, validator, and cache (difficulty=5).\n\n'
        "Invariants:\n"
        "- Account-scoped idempotency: keys are (tx.src, tx.tx_id). Re-executing a seen key\n"
        "  is a no-op returning False; executing the same tx_id from a different src succeeds\n"
        "  and returns True.\n"
        "- Fee conservation: execute debits (amount + fee) from src, credits amount to dst,\n"
        "  and credits fee to ledger.fee_pool so ledger.total_supply() is strictly conserved.\n"
        "- Atomic batches: if any transaction in execute_batch fails, account state, fee_pool,\n"
        "  recorded idempotency keys, and cached balances are all restored.\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "from typing import Sequence\n\n"
        "from cache import BalanceCache\n"
        "from ledger import Ledger\n"
        "from models import Transaction\n"
        "from validator import Validator\n\n\n"
        "class TransactionEngine:\n"
        "    def __init__(self, ledger: Ledger, validator: Validator, cache: BalanceCache) -> None:\n"
        "        self.ledger = ledger\n"
        "        self.validator = validator\n"
        "        self.cache = cache\n"
        "        self._seen_keys: set[tuple[str, str]] = set()\n\n"
        "    def execute(self, tx: Transaction) -> bool:\n"
        f"{exec_body}\n\n"
        "    def execute_batch(self, txs: Sequence[Transaction]) -> None:\n"
        f"{batch_body}\n\n"
        "    def get_available(self, account_id: str) -> int:\n"
        "        acct = self.ledger.get_account(account_id)\n"
        "        cached = self.cache.get(account_id, acct.version)\n"
        "        if cached is not None:\n"
        "            return cached\n"
        "        avail = acct.available\n"
        "        self.cache.put(account_id, acct.version, avail)\n"
        "        return avail\n"
    )

    return {
        "models.py": models_py,
        "ledger.py": ledger_py,
        "validator.py": validator_py,
        "cache.py": cache_py,
        "engine.py": engine_py,
    }


def _r2_oracle_tests_d5(max_tx_amount: int, initial_balance: int, accts: tuple[str, str, str]) -> str:
    a, b, c = accts
    half = max(50, max_tx_amount // 2)
    return textwrap.dedent(f'''\
        import unittest
        from cache import BalanceCache
        from ledger import Ledger
        from models import Transaction
        from validator import Validator
        from engine import TransactionEngine


        class TestR2LedgerSuiteD5(unittest.TestCase):
            def _make_engine(self):
                ledger = Ledger()
                ledger.create_account({a!r}, {initial_balance})
                ledger.create_account({b!r}, 100)
                ledger.create_account({c!r}, 0)
                validator = Validator(max_tx_amount={max_tx_amount})
                cache = BalanceCache()
                return TransactionEngine(ledger, validator, cache)

            def test_snapshot_isolation(self):
                eng = self._make_engine()
                acct = eng.ledger.get_account({a!r})
                snap = acct.snapshot()
                eng.ledger.apply_debit({a!r}, 100)
                self.assertEqual(snap.balance, {initial_balance})
                self.assertEqual(snap.version, 0)

            def test_debit_sign_version_and_fee_conservation(self):
                eng = self._make_engine()
                supply_before = eng.ledger.total_supply()
                ok = eng.execute(Transaction("t1", {a!r}, {b!r}, {half}, fee=7))
                self.assertTrue(ok)
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance - half - 7})
                self.assertEqual(eng.ledger.get_account({a!r}).version, 1)
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + half})
                self.assertEqual(eng.ledger.get_account({b!r}).version, 1)
                self.assertEqual(eng.ledger.fee_pool, 7)
                self.assertEqual(eng.ledger.total_supply(), supply_before)

            def test_validator_limit_and_fee_funds_check(self):
                eng = self._make_engine()
                eng.execute(Transaction("t_exact", {a!r}, {b!r}, {max_tx_amount}, fee=0))
                self.assertEqual(eng.ledger.get_account({b!r}).balance, {100 + max_tx_amount})
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_over", {a!r}, {b!r}, {max_tx_amount + 1}))
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_fee_short", {b!r}, {c!r}, {100 + max_tx_amount}, fee=1))

            def test_validator_respects_reservations_and_cache_watermark(self):
                eng = self._make_engine()
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                eng.ledger.reserve({a!r}, {initial_balance - 50})
                self.assertEqual(eng.get_available({a!r}), 50)
                with self.assertRaises(ValueError):
                    eng.execute(Transaction("t_res", {a!r}, {b!r}, 50, fee=1))
                eng.ledger.release_reservation({a!r}, 20)
                self.assertEqual(eng.get_available({a!r}), 70)
                eng.execute(Transaction("t_ok", {a!r}, {b!r}, 50, fee=5))
                self.assertEqual(eng.get_available({a!r}), 15)

            def test_account_scoped_idempotency(self):
                eng = self._make_engine()
                self.assertTrue(eng.execute(Transaction("shared_id", {a!r}, {b!r}, 40, fee=2)))
                self.assertFalse(eng.execute(Transaction("shared_id", {a!r}, {b!r}, 40, fee=2)))
                # Same tx_id from a DIFFERENT source account must execute cleanly.
                self.assertTrue(eng.execute(Transaction("shared_id", {b!r}, {c!r}, 25, fee=1)))
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance - 42})
                self.assertEqual(eng.ledger.get_account({b!r}).balance, 114)
                self.assertEqual(eng.ledger.get_account({c!r}).balance, 25)
                self.assertEqual(eng.ledger.fee_pool, 3)

            def test_batch_atomic_rollback_restores_fee_pool_cache_and_idempotency(self):
                eng = self._make_engine()
                supply_before = eng.ledger.total_supply()
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                with self.assertRaises(ValueError):
                    eng.execute_batch([
                        Transaction("b1", {a!r}, {b!r}, {half}, fee=5),
                        Transaction("b2", {a!r}, {c!r}, {max_tx_amount + 100}, fee=3),
                    ])
                self.assertEqual(eng.ledger.get_account({a!r}).balance, {initial_balance})
                self.assertEqual(eng.ledger.get_account({b!r}).balance, 100)
                self.assertEqual(eng.ledger.get_account({c!r}).balance, 0)
                self.assertEqual(eng.ledger.fee_pool, 0)
                self.assertEqual(eng.ledger.total_supply(), supply_before)
                self.assertEqual(eng.get_available({a!r}), {initial_balance})
                # Rolled-back idempotency key "b1" must be retryable.
                self.assertTrue(eng.execute(Transaction("b1", {a!r}, {b!r}, {half}, fee=5)))
                self.assertEqual(eng.ledger.fee_pool, 5)


        if __name__ == "__main__":
            unittest.main()
    ''')
