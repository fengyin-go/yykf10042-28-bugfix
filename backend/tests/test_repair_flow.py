"""维修领件扣减的回归验证：漏扣修复、回执幂等、并发冲突、崩溃恢复与故障备料。

运行：cd backend && .venv/bin/python -m unittest discover -s tests -v
每个用例前会把所有模块清空，用独立临时库文件，不影响 runtime 数据。
"""
from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import threading
import unittest

_tmpdir = tempfile.mkdtemp(prefix="workbench-test-")
os.environ["WORKBENCH_DB"] = os.path.join(_tmpdir, "test.sqlite3")

from app.services import SERVICES  # noqa: E402
from app.store import store  # noqa: E402

maintenance = SERVICES["maintenance"]
sparepart = SERVICES["sparepart"]
fault = SERVICES["fault"]


def reset_modules() -> None:
    with sqlite3.connect(os.environ["WORKBENCH_DB"]) as db:
        for name in store.module_names():
            db.execute("UPDATE modules SET records=? WHERE name=?", (json.dumps([]), name))
        db.commit()


def register_spare(name: str, spec: str, qty, safety="1") -> dict:
    entry, missing = sparepart.create_entry({
        "备件名称": name, "规格型号": spec, "现有数量": str(qty), "安全存量": safety,
    })
    assert not missing, missing
    entry, message = sparepart.run_action(entry["id"], "确认备件")
    assert entry is not None, message
    return entry


def register_maintenance(part: str, reg_no: str = "") -> dict:
    values = {
        "维修日期": "2026-12-02", "维修内容": "更换灯芯", "更换部件": part,
        "维修人员": "现场班组", "登记编号": reg_no,
    }
    entry, missing = maintenance.create_entry(values)
    assert not missing, missing
    return entry


def spare_row(row_id: int) -> dict:
    return sparepart.get_entry(row_id)


def maint_row(row_id: int) -> dict:
    return maintenance.get_entry(row_id)


def all_tickets() -> list[dict]:
    tickets = []
    for row in store.rows("sparepart"):
        for ticket in row.get("待领清单") or []:
            tickets.append(ticket)
    return tickets


class RepairFlowTest(unittest.TestCase):
    def setUp(self) -> None:
        reset_modules()

    def test_confirm_deducts_stock_and_writes_receipt(self):
        b06 = register_spare("灯芯", "B06", 3)
        b07 = register_spare("灯芯", "B07", 5)
        order = register_maintenance("B06", "MAIN-1001")

        confirmed, message = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNotNone(confirmed, message)

        # 从三个 B06 办一次领料后应余两个，另一同名型号仍有原数。
        self.assertEqual(int(spare_row(b06["id"])["现有数量"]), 2)
        self.assertEqual(int(spare_row(b07["id"])["现有数量"]), 5)

        # 维修详情与备件待领清单对同一笔扣减使用同一回执号。
        done = maint_row(order["id"])
        self.assertEqual(done["status"], "已确认")
        self.assertEqual(done["领件状态"], "已领取")
        self.assertTrue(done["领件回执"])
        tickets = spare_row(b06["id"])["待领清单"]
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0]["回执号"], done["领件回执"])
        self.assertEqual(tickets[0]["维修单id"], order["id"])
        self.assertEqual(tickets[0]["维修单号"], "MAIN-1001")
        self.assertEqual(tickets[0]["数量"], 1)
        self.assertEqual(spare_row(b07["id"])["待领清单"], [])

    def test_confirm_is_idempotent_per_order(self):
        b06 = register_spare("灯芯", "B06", 3)
        order = register_maintenance("B06")

        first, _ = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNotNone(first)
        again, message = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNotNone(again)
        self.assertIn("沿用历史领件回执", message)

        # 每张原维修单只扣一次：数量不变、回执唯一、不得用重送扣第二件。
        self.assertEqual(int(spare_row(b06["id"])["现有数量"]), 2)
        self.assertEqual(len(all_tickets()), 1)
        self.assertEqual(maint_row(order["id"])["领件回执"], first["领件回执"])

    def test_zero_stock_confirm_fails_without_receipt(self):
        b06 = register_spare("灯芯", "B06", 0)
        order = register_maintenance("B06")

        failed, message = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNone(failed)
        self.assertIn("库存为零", message)

        # 未受理的原单：不扣任何 B06、不发领件完成回执、状态保持待处理。
        pending = maint_row(order["id"])
        self.assertEqual(pending["status"], "草稿")
        self.assertEqual(pending["领件回执"], "")
        self.assertEqual(pending["领件状态"], "待处理")
        self.assertEqual(spare_row(b06["id"])["待领清单"], [])
        self.assertEqual(int(spare_row(b06["id"])["现有数量"]), 0)

    def test_restock_lets_original_order_proceed(self):
        register_spare("灯芯", "B06", 0)
        order = register_maintenance("B06")
        failed, _ = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNone(failed)

        # 补货（同规格新入库）后按原单继续办理。
        restock = register_spare("灯芯", "B06", 1)
        confirmed, _ = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNotNone(confirmed)
        self.assertEqual(int(spare_row(restock["id"])["现有数量"]), 0)
        self.assertEqual(len(all_tickets()), 1)

        # 已领件沿用历史回执，重送不再扣第二件。
        again, message = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNotNone(again)
        self.assertIn("沿用历史领件回执", message)
        self.assertEqual(len(all_tickets()), 1)

    def test_concurrent_confirm_only_one_wins(self):
        b06 = register_spare("灯芯", "B06", 1)
        first_order = register_maintenance("B06")
        second_order = register_maintenance("B06")

        barrier = threading.Barrier(2)
        results: list[tuple[dict | None, str]] = []

        def confirm(order_id: int) -> None:
            barrier.wait()
            results.append(maintenance.run_action(order_id, "确认维修"))

        threads = [
            threading.Thread(target=confirm, args=(first_order["id"],)),
            threading.Thread(target=confirm, args=(second_order["id"],)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # 两个窗口同时提交只能领走一个，不能发出两份领件完成回执。
        succeeded = [entry for entry, _ in results if entry is not None]
        self.assertEqual(len(succeeded), 1)
        self.assertEqual(int(spare_row(b06["id"])["现有数量"]), 0)
        self.assertEqual(len(all_tickets()), 1)
        loser_id = second_order["id"] if succeeded[0]["id"] == first_order["id"] else first_order["id"]
        loser = maint_row(loser_id)
        self.assertNotEqual(loser["status"], "已确认")
        self.assertEqual(loser["领件回执"], "")

    def test_delivered_spare_survives_failed_confirm_and_recovers(self):
        b06 = register_spare("灯芯", "B06", 1, safety="1")
        order = register_maintenance("B06", "MAIN-2001")

        # 库房已受理并交出最后一件 B06（独立交付小票落库），维修确认在写入前失败。
        ticket, reused, reason = maintenance._claim_spare(dict(order), "B06")
        self.assertIsNotNone(ticket, reason)
        self.assertFalse(reused)
        self.assertEqual(int(spare_row(b06["id"])["现有数量"]), 0)
        self.assertEqual(maint_row(order["id"])["status"], "草稿")

        # 应急故障此时备料：B06 已被这笔维修占用，不可领。
        emergency, missing = fault.create_entry({
            "故障时间": "2026-12-02", "故障现象": "灯器不亮", "影响范围": "航段",
        })
        self.assertFalse(missing)
        confirmed_fault, _ = fault.run_action(emergency["id"], "确认故障")
        self.assertIn("部件不足", confirmed_fault["附注"] or "")

        # 已交付的备件不变可领；按原维修单用小票恢复，不重试再扣。
        recovered, message = maintenance.run_action(order["id"], "确认维修")
        self.assertIsNotNone(recovered)
        self.assertIn("沿用历史领件回执", message)
        self.assertEqual(recovered["领件回执"], ticket["回执号"])
        self.assertEqual(int(spare_row(b06["id"])["现有数量"]), 0)
        self.assertEqual(len(all_tickets()), 1)

        # 再补入一件 B06，确认故障才能办理其备料。
        register_spare("灯芯", "B06", 1, safety="1")
        emergency2, _ = fault.create_entry({
            "故障时间": "2026-12-02", "故障现象": "灯器不亮", "影响范围": "航段",
        })
        confirmed_fault2, _ = fault.run_action(emergency2["id"], "确认故障")
        self.assertNotIn("部件不足", confirmed_fault2["附注"] or "")

    def test_fault_confirm_tolerates_non_numeric_safety_stock(self):
        register_spare("灯芯", "B06", 3, safety="备件管理样例")
        report, _ = fault.create_entry({
            "故障时间": "2026-12-02", "故障现象": "灯器不亮", "影响范围": "航段",
        })
        confirmed, message = fault.run_action(report["id"], "确认故障")
        self.assertIsNotNone(confirmed, message)
        self.assertNotIn("部件不足", confirmed["附注"] or "")


if __name__ == "__main__":
    unittest.main()
