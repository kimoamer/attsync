"""Run isolated API logic tests using minimal dependency stubs, never a live Frappe site."""
import datetime
import importlib
import sys
import types
import unittest

def module(name):
    mod = types.ModuleType(name)
    sys.modules[name] = mod
    if "." in name:
        parent, child = name.rsplit(".", 1)
        if parent not in sys.modules:
            module(parent)
        setattr(sys.modules[parent], child, mod)
    return mod

frappe = module("frappe")
frappe.whitelist = lambda **kwargs: lambda fn: fn
frappe.QueryDeadlockError = type("QueryDeadlockError", (Exception,), {})
frappe.QueryTimeoutError = type("QueryTimeoutError", (Exception,), {})
utils = module("frappe.utils")
utils.flt = lambda v: float(v or 0)
utils.getdate = lambda v: datetime.date.fromisoformat(str(v))
utils.get_datetime = lambda v: datetime.datetime.fromisoformat(str(v))
utils.get_time = lambda v: datetime.time.fromisoformat(str(v))
utils.now_datetime = lambda: datetime.datetime(2026, 12, 1, 8)
module("erpnext.setup.doctype.employee.employee").get_holiday_list_for_employee = lambda *a, **k: None
module("erpnext.setup.doctype.holiday_list.holiday_list").is_holiday = lambda *a: False

suite = unittest.TestSuite()
for name in ("attsync.tests.test_api", "attsync.tests.test_sync_security",
             "attsync.tests.test_attendance_integration", "attsync.tests.test_source_normalizer", "attsync.tests.test_receipt_integrity",
             "attsync.tests.test_cross_request", "attsync.tests.test_claim_owner"):
    suite.addTests(unittest.defaultTestLoader.loadTestsFromModule(importlib.import_module(name)))
result = unittest.TextTestRunner(verbosity=2).run(suite)
raise SystemExit(not result.wasSuccessful())
