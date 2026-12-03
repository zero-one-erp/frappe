# Copyright (c) 2020, Frappe Technologies Pvt. Ltd. and Contributors
# License: MIT. See LICENSE

import time
from unittest.mock import patch

from redis.exceptions import DataError, ResponseError
from werkzeug.wrappers import Response

import frappe
import frappe.rate_limiter
from frappe.rate_limiter import RateLimiter, rate_limit
from frappe.tests import IntegrationTestCase
from frappe.utils import cint, set_request


class TestRateLimiter(IntegrationTestCase):
	def test_apply_with_limit(self):
		frappe.conf.rate_limit = {"window": 86400, "limit": 1}
		frappe.rate_limiter.apply()

		self.assertTrue(hasattr(frappe.local, "rate_limiter"))
		self.assertIsInstance(frappe.local.rate_limiter, RateLimiter)

		frappe.cache.delete(frappe.local.rate_limiter.key)
		delattr(frappe.local, "rate_limiter")

	def test_apply_without_limit(self):
		frappe.conf.rate_limit = None
		frappe.rate_limiter.apply()

		self.assertFalse(hasattr(frappe.local, "rate_limiter"))

	def test_respond_over_limit(self):
		limiter = RateLimiter(1, 86400)
		time.sleep(1)
		limiter.update()

		frappe.conf.rate_limit = {"window": 86400, "limit": 1}
		self.assertRaises(frappe.TooManyRequestsError, frappe.rate_limiter.apply)
		frappe.rate_limiter.update()

		response = frappe.rate_limiter.respond()

		self.assertIsInstance(response, Response)
		self.assertEqual(response.status_code, 429)

		headers = frappe.local.rate_limiter.headers()
		self.assertIn("Retry-After", headers)
		self.assertIn("X-RateLimit-Reset", headers)
		self.assertIn("X-RateLimit-Limit", headers)
		self.assertIn("X-RateLimit-Remaining", headers)
		self.assertTrue(int(headers["X-RateLimit-Reset"]) <= 86400)
		self.assertEqual(int(headers["X-RateLimit-Limit"]), 1000000)
		self.assertEqual(int(headers["X-RateLimit-Remaining"]), 0)

		frappe.cache.delete(limiter.key)
		frappe.cache.delete(frappe.local.rate_limiter.key)
		delattr(frappe.local, "rate_limiter")

	def test_respond_under_limit(self):
		frappe.conf.rate_limit = {"window": 86400, "limit": 0.01}
		frappe.rate_limiter.apply()
		frappe.rate_limiter.update()
		response = frappe.rate_limiter.respond()
		self.assertEqual(response, None)

		frappe.cache.delete(frappe.local.rate_limiter.key)
		delattr(frappe.local, "rate_limiter")

	def test_headers_under_limit(self):
		frappe.conf.rate_limit = {"window": 86400, "limit": 1}
		frappe.rate_limiter.apply()
		frappe.rate_limiter.update()
		headers = frappe.local.rate_limiter.headers()
		self.assertNotIn("Retry-After", headers)
		self.assertIn("X-RateLimit-Reset", headers)
		self.assertTrue(int(headers["X-RateLimit-Reset"] < 86400))
		self.assertEqual(int(headers["X-RateLimit-Limit"]), 1000000)
		self.assertEqual(int(headers["X-RateLimit-Remaining"]), 1000000)

		frappe.cache.delete(frappe.local.rate_limiter.key)
		delattr(frappe.local, "rate_limiter")

	def test_reject_over_limit(self):
		limiter = RateLimiter(0.01, 86400)
		time.sleep(0.01)
		limiter.update()

		limiter = RateLimiter(0.01, 86400)
		self.assertRaises(frappe.TooManyRequestsError, limiter.apply)

		frappe.cache.delete(limiter.key)

	def test_do_not_reject_under_limit(self):
		limiter = RateLimiter(0.01, 86400)
		time.sleep(0.01)
		limiter.update()

		limiter = RateLimiter(0.02, 86400)
		self.assertEqual(limiter.apply(), None)

		frappe.cache.delete(limiter.key)

	def test_update_method(self):
		limiter = RateLimiter(0.01, 86400)
		time.sleep(0.01)
		limiter.update()

		self.assertEqual(limiter.duration, cint(frappe.cache.get(limiter.key)))

		frappe.cache.delete(limiter.key)

	def test_window_expires(self):
		limiter = RateLimiter(1000, 1)
		self.assertTrue(frappe.cache.exists(limiter.key, shared=True))
		limiter.update()
		self.assertTrue(frappe.cache.exists(limiter.key, shared=True))
		time.sleep(1.1)
		self.assertFalse(frappe.cache.exists(limiter.key, shared=True))
		frappe.cache.delete(limiter.key)

	def test_update_keeps_a_window_when_the_counter_expired(self):
		limiter = RateLimiter(1, 86400)
		self.addCleanup(frappe.cache.delete, limiter.key)
		# the window ends while the request runs
		frappe.cache.delete(limiter.key)
		limiter.update()

		self.assertGreater(frappe.cache.ttl(limiter.key), 0)

	def test_counter_without_expiry_gets_one(self):
		limiter = RateLimiter(1, 86400)
		self.addCleanup(frappe.cache.delete, limiter.key)
		frappe.cache.persist(limiter.key)
		limiter.update()

		self.assertGreater(frappe.cache.ttl(limiter.key), 0)

	def test_window_that_is_not_an_integer_is_refused(self):
		def fractional_window_counters():
			return [k for k in frappe.cache.get_keys("rate-limit-counter-") if k.endswith(b".0")]

		self.addCleanup(lambda: frappe.cache.delete_value(fractional_window_counters(), make_keys=False))
		self.assertRaises(ResponseError, RateLimiter, 1, 1.5)
		self.assertEqual(fractional_window_counters(), [])

	def test_negative_window_is_refused(self):
		self.assertRaises(ResponseError, RateLimiter, 1, -60)


@rate_limit(limit=2, seconds=60)
def _limited():
	return "ok"


@rate_limit(limit=1, seconds=1)
def _limited_briefly():
	return "ok"


class TestRateLimitDecorator(IntegrationTestCase):
	def setUp(self):
		for attr in ("request", "request_ip"):
			if hasattr(frappe.local, attr):
				self.addCleanup(setattr, frappe.local, attr, getattr(frappe.local, attr))
			else:
				self.addCleanup(delattr, frappe.local, attr)
		self.addCleanup(frappe.form_dict.pop, "cmd", None)
		self.addCleanup(frappe.cache.delete_keys, "rl:")
		frappe.cache.delete_keys("rl:")

		set_request(method="GET", path="/api/method/ping")
		frappe.local.request_ip = "127.0.0.1"
		frappe.form_dict.cmd = "ping"

	def get_counter(self):
		(key,) = frappe.cache.get_keys("rl:")
		return key

	def test_limit_within_window(self):
		self.assertEqual(_limited(), "ok")
		self.assertEqual(_limited(), "ok")
		self.assertRaises(frappe.RateLimitExceededError, _limited)

		ttl = frappe.cache.ttl(self.get_counter())
		self.assertTrue(0 < ttl <= 60)

	def test_counter_expiring_between_commands_keeps_a_window(self):
		_limited()
		key = self.get_counter()
		execute_command = frappe.cache.execute_command
		commands = []

		def expire_before_second_command(*args, **options):
			# the window ends after the limiter's first command on the counter, before its next one
			if key in args:
				commands.append(args[0])
				if len(commands) == 2:
					execute_command("DEL", key)
			return execute_command(*args, **options)

		with patch.object(frappe.cache, "execute_command", expire_before_second_command):
			_limited()

		self.assertGreater(frappe.cache.ttl(key), 0)

	def test_counter_without_expiry_is_not_refused_forever(self):
		_limited_briefly()
		# a counter left above the limit without an expiry
		frappe.cache.set(self.get_counter(), 5)
		self.assertRaises(frappe.RateLimitExceededError, _limited_briefly)

		time.sleep(1.1)
		self.assertEqual(_limited_briefly(), "ok")

	def assert_window_refused(self, seconds, error):
		limited = rate_limit(limit=1, seconds=seconds)(lambda: "ok")
		self.assertRaises(error, limited)
		self.assertRaises(error, limited)
		self.assertEqual(frappe.cache.get_keys("rl:"), [])

	def test_zero_window_is_refused(self):
		self.assert_window_refused(0, ResponseError)

	def test_negative_window_is_refused(self):
		self.assert_window_refused(-1, ResponseError)

	def test_fractional_window_is_refused(self):
		self.assert_window_refused(1.5, ResponseError)

	def test_window_that_is_not_a_number_is_refused(self):
		self.assert_window_refused("a minute", ResponseError)

	def test_missing_window_is_refused(self):
		self.assert_window_refused(None, DataError)

	def test_window_given_as_digits_is_counted(self):
		limited = rate_limit(limit=1, seconds="60")(lambda: "ok")
		self.assertEqual(limited(), "ok")
		self.assertRaises(frappe.RateLimitExceededError, limited)
		self.assertTrue(0 < frappe.cache.ttl(self.get_counter()) <= 60)
