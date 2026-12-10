"""BMC 資訊與帳號（AC-18～20）。"""
from __future__ import annotations

import unittest

from bmclab.cases import info
from bmclab.framework import Params, RESET_PATH
from bmclab.types import ReadError, State, Status, TransportError
from tests.test_cases_power import CaseLab
from tests.test_framework import Lab

On, Off = State.On, State.Off
PASS, FAIL, BLOCKED = Status.PASS, Status.FAIL, Status.BLOCKED
GOOD, WRONG = "good-pass", "wrong-pass"
RO_USER, RO_PW = "ro", "Ro-pass-1234"
FW = ["info_firmware_version", "info_firmware_inventory", "info_event_logs_readable"]
WP = ["auth_wrong_password_ipmi", "auth_wrong_password_redfish", "auth_valid_after_wrong_password"]
RO = ["auth_readonly_read", "auth_readonly_reset_denied"]


def scenario(name):
    return next(s for s in info.SCENARIOS if s.name == name)


class InfoLab(CaseLab):
    def __init__(self, power=On):
        super().__init__(power)
        self.redfish.user = "root"
        self.redfish.routes.update({
            info.MANAGER_PATH: (200, {"FirmwareVersion": "2.13.0"}),
            info.FIRMWARE_INVENTORY_PATH: (200, {"Members": [{"@odata.id": "/a"}, {"@odata.id": "/b"}]}),
            info.EVENT_LOG_PATH: (200, {"Members": []}),
            info.SYSTEM_PATH: self._system,
            info.ACCOUNTS_PATH: self._accounts,
        })
        self.ro_read = lambda: 200          # 唯讀帳號讀 Systems/system 的回應碼
        self.account_code = 201
        self.good_system_code = 200

    def _system(self, method, path, body, auth):
        if auth is None or auth == ("root", GOOD):
            return self.good_system_code, {}
        if auth == (RO_USER, RO_PW):
            return self.ro_read(), {}
        return 401, {}

    def _accounts(self, method, path, body, auth):
        self.created = body
        return self.account_code, {}

    def go(self, name, **kw):
        kw.setdefault("params", Params(readonly_user=RO_USER, readonly_password=RO_PW, wrong_password=WRONG))
        return self.run(scenario(name), **kw)


class FirmwareTests(unittest.TestCase):
    def test_declaration(self):
        self.assertEqual([t[0] for s in info.SCENARIOS for t in s.tests], FW + WP + RO)
        self.assertEqual({t[2] for s in info.SCENARIOS for t in s.tests}, {"AC-18", "AC-19", "AC-20"})
        self.assertEqual(scenario("auth_readonly").start_state, On)

    def test_pass_and_versions_recorded(self):
        lab = InfoLab()
        res = lab.go("info")
        self.assertEqual([res[n].status for n in FW], [PASS] * 3, [r.reason for r in res.values()])
        self.assertEqual(lab.runner.data.bmc_version_redfish, "2.13.0")
        self.assertEqual(lab.runner.data.bmc_version_ipmi, "2.13")

    def test_empty_redfish_version_fails_but_ipmi_version_still_recorded(self):
        lab = InfoLab()
        lab.redfish.routes[info.MANAGER_PATH] = (200, {"FirmwareVersion": " "})
        res = lab.go("info")
        self.assertEqual(res[FW[0]].status, FAIL)
        self.assertIn("FirmwareVersion", res[FW[0]].reason)
        self.assertEqual(lab.runner.data.bmc_version_ipmi, "2.13")
        self.assertEqual(res[FW[1]].status, PASS)

    def test_missing_ipmi_version_fails(self):
        lab = InfoLab()
        lab.ipmi.mc_info_text = "Device ID : 32\n"
        res = lab.go("info")
        self.assertEqual(res[FW[0]].status, FAIL)
        self.assertIn("IPMI", res[FW[0]].reason)
        self.assertEqual(lab.runner.data.bmc_version_redfish, "2.13.0")

    def test_manager_http_error_fails(self):
        lab = InfoLab()
        lab.redfish.routes[info.MANAGER_PATH] = (500, {})
        r = lab.go("info")[FW[0]]
        self.assertEqual(r.status, FAIL)
        self.assertIn("HTTP 500", r.reason)

    def test_inventory_empty_or_bad(self):
        for body, code in (({"Members": []}, 200), ({}, 200), ({"Members": [{"@odata.id": "/a"}]}, 500)):
            with self.subTest(body=body, code=code):
                lab = InfoLab()
                lab.redfish.routes[info.FIRMWARE_INVENTORY_PATH] = (code, body)
                self.assertEqual(lab.go("info")[FW[1]].status, FAIL if code != 200 or not body.get("Members") else PASS)

    def test_inventory_counts_in_evidence(self):
        r = InfoLab().go("info")[FW[1]]
        self.assertIn("2 筆", r.evidence[0])

    def test_event_logs_empty_is_fine_and_failures_named(self):
        lab = InfoLab()
        r = lab.go("info")[FW[2]]
        self.assertEqual(r.status, PASS)
        self.assertIn("SEL 讀到 0 筆", r.evidence[0])
        lab = InfoLab()
        lab.ipmi.fail("sel_entries", ReadError("壞掉"), times=None)
        r = lab.go("info")[FW[2]]
        self.assertEqual(r.status, FAIL)
        self.assertIn("SEL", r.reason)
        lab = InfoLab()
        lab.redfish.routes[info.EVENT_LOG_PATH] = (500, {})
        r = lab.go("info")[FW[2]]
        self.assertEqual(r.status, FAIL)
        self.assertIn("EventLog", r.reason + str(r.evidence) + info.EVENT_LOG_PATH)
        lab = InfoLab()
        lab.redfish.routes[info.EVENT_LOG_PATH] = (200, {"x": 1})
        self.assertEqual(lab.go("info")[FW[2]].status, FAIL)

    def test_no_reply_fails_or_blocked_when_lost(self):
        lab = InfoLab()
        lab.redfish.fail("get", TransportError("逾時"), times=1)
        self.assertEqual(lab.go("info")[FW[0]].status, FAIL)
        lab = InfoLab()
        lab.na(0.5)
        lab.redfish.fail("get", TransportError("逾時"), times=None)
        res = lab.go("info")
        self.assertEqual([res[n].status for n in FW], [BLOCKED] * 3)


class WrongPasswordTests(unittest.TestCase):
    def test_pass_and_only_one_attempt_each(self):
        lab = InfoLab()
        res = lab.go("auth_wrong")
        self.assertEqual([res[n].status for n in WP], [PASS] * 3, [r.reason for r in res.values()])
        self.assertEqual(lab.ipmi.calls_of("try_password"), [("try_password", WRONG)])
        wrong_gets = [c for c in lab.redfish.calls_of("get") if c[3] and c[3][1] == WRONG]
        self.assertEqual(len(wrong_gets), 1)
        self.assertEqual(wrong_gets[0][3], ("root", WRONG))
        # 前後各用正確密碼查一次
        self.assertEqual(len(lab.ipmi.calls_of("power_status")), 2)
        self.assertEqual(len([c for c in lab.redfish.calls_of("get") if c[3] is None]), 2)

    def test_ipmi_accepts_wrong_password_fails(self):
        lab = InfoLab()
        lab.ipmi.valid_password = WRONG
        res = lab.go("auth_wrong")
        self.assertEqual([res[n].status for n in WP], [FAIL, PASS, PASS])
        self.assertIn("連線成功", res[WP[0]].actual)

    def test_redfish_wrong_password_not_401_fails(self):
        for code in (200, 403):
            with self.subTest(code):
                lab = InfoLab()
                lab.redfish.routes[info.SYSTEM_PATH] = lambda m, p, b, a, code=code: (
                    (code, {}) if a and a[1] == WRONG else (200, {}))
                res = lab.go("auth_wrong")
                self.assertEqual(res[WP[1]].status, FAIL)
                self.assertIn(f"HTTP {code}", res[WP[1]].reason)

    def test_account_locked_after_wrong_password_fails(self):
        lab = InfoLab()
        locked = {"v": False}

        def system(m, p, b, a):
            if a and a[1] == WRONG:
                locked["v"] = True
                return 401, {}
            return (401 if locked["v"] else 200), {}
        lab.redfish.routes[info.SYSTEM_PATH] = system
        res = lab.go("auth_wrong")
        self.assertEqual([res[n].status for n in WP], [PASS, PASS, FAIL])
        self.assertIn("HTTP 401", res[WP[2]].reason)

    def test_ipmi_lost_access_after_wrong_password_fails(self):
        lab = InfoLab()
        lab.ipmi.fail("power_status", TransportError("連不上"), times=None)
        res = lab.go("auth_wrong")
        self.assertEqual(res[WP[2]].status, FAIL)
        self.assertTrue(any("基準查詢失敗" in e for e in res[WP[2]].evidence))

    def test_bmc_lost_is_blocked(self):
        lab = InfoLab()
        lab.na(0.2)
        lab.ipmi.fail("try_password", TransportError("連不上"), times=None)
        res = lab.go("auth_wrong")
        self.assertEqual(res[WP[0]].status, BLOCKED)


class ReadonlyTests(unittest.TestCase):
    def test_pass_creates_readonly_role_and_power_stays_on(self):
        lab = InfoLab()
        res = lab.go("auth_readonly")
        self.assertEqual([res[n].status for n in RO], [PASS] * 2, [r.reason for r in res.values()])
        self.assertEqual(lab.created["RoleId"], "ReadOnly")
        self.assertEqual(lab.created["UserName"], RO_USER)
        self.assertEqual(lab.board._power, On)
        # 唯讀帳號的 ForceOff 是用唯讀帳號送的
        post = [c for c in lab.redfish.calls_of("post") if c[1] == RESET_PATH and c[4] == (RO_USER, RO_PW)]
        self.assertEqual(len(post), 1)
        self.assertEqual(post[0][2], {"ResetType": "ForceOff"})

    def test_401_is_also_denied(self):
        lab = InfoLab()
        lab.readonly_code = 401
        self.assertEqual(lab.go("auth_readonly")[RO[1]].status, PASS)

    def test_reset_accepted_fails(self):
        for code in (200, 204):
            with self.subTest(code):
                lab = InfoLab()
                lab.readonly_code = code
                lab.readonly_effective = True
                r = lab.go("auth_readonly")[RO[1]]
                self.assertEqual(r.status, FAIL)
                self.assertIn(f"HTTP {code}", r.reason)
                self.assertIn("全程 On", r.reason)

    def test_denied_but_power_dropped_anyway_fails(self):
        lab = InfoLab()
        lab.readonly_code = 403
        lab.readonly_effective = True   # 回 403 但還是關機
        r = lab.go("auth_readonly")[RO[1]]
        self.assertEqual(r.status, FAIL)
        self.assertIn("power_off", r.reason)
        self.assertNotIn("應該被拒", r.reason)

    def test_power_drop_within_10_seconds_counts_only_by_board_events(self):
        lab = InfoLab()
        lab.override = lambda t: dict(power=Off) if t > 3 else None    # 輪詢樣本說 Off，但模擬器沒有掉電事件
        r = lab.go("auth_readonly")[RO[1]]
        self.assertEqual(r.status, PASS)
        lab = InfoLab()
        lab.readonly_effective = False
        lab.clock.after(8, lambda: lab.board.simulate_power_off("fault"))   # 送出後晚幾秒才掉電
        r = lab.go("auth_readonly")[RO[1]]
        self.assertEqual(r.status, FAIL)

    def test_read_denied_fails_but_reset_test_independent(self):
        lab = InfoLab()
        lab.ro_read = lambda: 401
        res = lab.go("auth_readonly")
        self.assertEqual([res[n].status for n in RO], [FAIL, PASS])
        self.assertIn("HTTP 401", res[RO[0]].actual)

    def test_read_ok_after_short_delay_passes(self):
        lab = InfoLab()
        lab.ro_read = lambda: 200 if lab.clock.now() - lab.t0 > 3 else 401
        self.assertEqual(lab.go("auth_readonly")[RO[0]].status, PASS)

    def test_create_account_failure_blocks_both(self):
        for code in (400, 500):
            with self.subTest(code):
                lab = InfoLab()
                lab.account_code = code
                res = lab.go("auth_readonly")
                self.assertEqual([res[n].status for n in RO], [BLOCKED] * 2)
                self.assertIn(f"HTTP {code}", res[RO[0]].reason)

    def test_create_account_no_reply_blocks_both(self):
        lab = InfoLab()
        lab.redfish.fail("post", TransportError("逾時"), times=1)
        lab.redfish.routes[RESET_PATH] = lab._route
        res = lab.go("auth_readonly")
        self.assertEqual([res[n].status for n in RO], [BLOCKED] * 2)
        self.assertIn("沒有回應", res[RO[0]].reason)

    def test_bmc_lost_during_read_blocks(self):
        lab = InfoLab()
        lab.ro_read = lambda: 401
        lab.na(0.8)
        res = lab.go("auth_readonly")
        self.assertEqual(res[RO[0]].status, BLOCKED)


if __name__ == "__main__":
    unittest.main()
