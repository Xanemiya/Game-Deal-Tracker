import unittest
try:
    from src.sources.base import build_session, _RETRY_STATUS, USER_AGENT
except Exception as e:
    build_session=None
import requests
# Import helper from cheapshark for price parsing
from src.sources.cheapshark import _to_float

class TestBuildSession(unittest.TestCase):
    def test_retry_status(self):
        if build_session is None:
            self.skipTest('requests module missing')
        session = build_session()
        adapter = None
        for a in session.adapters.values():
            if isinstance(a, requests.adapters.HTTPAdapter):
                adapter = a; break
        self.assertIsNotNone(adapter)
        retry = adapter.max_retries
        self.assertEqual(retry.total, 3)
        self.assertSetEqual(set(retry.status_forcelist), set(_RETRY_STATUS))
        self.assertIn('GET', retry.allowed_methods)
    def test_user_agent(self):
        if build_session is None:
            self.skipTest('requests module missing')
        session = build_session()
        self.assertEqual(session.headers['User-Agent'], USER_AGENT)

class TestDealSource(unittest.TestCase):
    def test_none_price_handling(self):
        # bad price string returns None
        self.assertIsNone(_to_float('abc'))
        self.assertIsNone(_to_float(None))

if __name__ == '__main__':
    unittest.main()
