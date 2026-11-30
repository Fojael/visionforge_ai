import unittest

from django.db import transaction


class DatabaseTestCase(unittest.TestCase):
    """Run database tests in a rollback-only transaction on the configured DB."""

    def setUp(self):
        super().setUp()
        self._test_transaction = transaction.atomic()
        self._test_transaction.__enter__()
        self.addCleanup(self._rollback_test_transaction)

    def _rollback_test_transaction(self):
        if self._test_transaction is not None:
            transaction.set_rollback(True)
            self._test_transaction.__exit__(None, None, None)
            self._test_transaction = None
